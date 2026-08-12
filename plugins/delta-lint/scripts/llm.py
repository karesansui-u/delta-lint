"""LLM backend abstraction — single source of truth for all LLM calls.

All detection/verification/fix-generation calls go through call_llm().
Backends: ClaudeCLI ($0, subscription) → AnthropicAPI (SDK) → HTTPFallback (requests).
         CodexCLI (OpenAI Codex CLI, per-user opt-in via ~/.delta-lint/config.json).

Thread-safe: safe to call from ThreadPoolExecutor (deep_verifier).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from typing import Protocol


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


DEFAULT_MODEL = "claude-sonnet-4-20250514"
DEFAULT_TIMEOUT = 600  # seconds
CODEX_CLI_TIMEOUT = _int_env("DELTA_LINT_CODEX_TIMEOUT", DEFAULT_TIMEOUT)
CODEX_REASONING_EFFORT = os.environ.get("DELTA_LINT_CODEX_REASONING_EFFORT", "xhigh")
CODEX_MODEL_ENV = "DELTA_LINT_CODEX_MODEL"
CODEX_IGNORE_USER_CONFIG_ENV = "DELTA_LINT_CODEX_IGNORE_USER_CONFIG"


AUTH_FAILURE_MARKERS = (
    "Not logged in",
    "Please run /login",
    "Invalid API key",
    "authentication failed",
)


def _looks_like_auth_failure(text: str) -> bool:
    return any(marker.lower() in text.lower() for marker in AUTH_FAILURE_MARKERS)


# ---------------------------------------------------------------------------
# Backend protocol
# ---------------------------------------------------------------------------

class LLMBackend(Protocol):
    """Any LLM backend must implement this."""

    def complete(self, system: str, user: str, model: str, timeout: int,
                 temperature: float = 0.0) -> str: ...


class LLMTimeoutError(RuntimeError):
    """An LLM process exceeded its deadline and must not be retried."""


# ---------------------------------------------------------------------------
# Backend implementations
# ---------------------------------------------------------------------------

class ClaudeCLI:
    """claude -p (subscription CLI, $0 cost). Default for local use."""

    def complete(self, system: str, user: str, model: str, timeout: int,
                 temperature: float = 0.0) -> str:
        prompt = system + "\n\n" + user
        # --strict-mcp-config: MCP サーバを一切ロードしない。コード分析に MCP は不要で、
        # 重い/死んだ MCP（廃止 SSE 等）の初期化待ちで claude -p が hang するのを防ぐ。
        result = subprocess.run(
            ["claude", "-p", "--strict-mcp-config"],
            input=prompt,
            capture_output=True, text=True, timeout=timeout,
        )
        combined_output = f"{result.stdout}\n{result.stderr}"
        if _looks_like_auth_failure(combined_output):
            raise RuntimeError(f"claude -p authentication failed: {combined_output[:300]}")
        # Hook failures (e.g. SessionEnd) cause non-zero exit even when output is valid
        if result.stdout.strip():
            return result.stdout
        if result.returncode != 0:
            raise RuntimeError(f"claude -p failed: {result.stderr[:300]}")
        return result.stdout


class CodexCLI:
    """codex exec (OpenAI Codex CLI, isolated for predictable automation)."""

    def complete(self, system: str, user: str, model: str, timeout: int,
                 temperature: float = 0.0) -> str:
        prompt = (
            "You are a non-interactive inference backend. Answer the supplied "
            "task directly from its content. Do not call tools or inspect the "
            "workspace.\n\n"
            + system + "\n\n" + user
        )
        effective_timeout = min(timeout, CODEX_CLI_TIMEOUT)
        with tempfile.TemporaryDirectory(prefix="delta-lint-codex-") as tmp_dir:
            tmp_path = os.path.join(tmp_dir, "response.txt")
            command = [
                "codex", "exec",
                # Keep project/user rules out of this backend call, but preserve
                # the user's Codex model defaults unless explicitly disabled.
                "--ignore-rules", "--ephemeral",
                "--skip-git-repo-check", "--sandbox", "read-only",
                "-c", f'model_reasoning_effort="{CODEX_REASONING_EFFORT}"',
                "--output-last-message", tmp_path, "-",
            ]
            if _env_truthy(CODEX_IGNORE_USER_CONFIG_ENV):
                command.insert(2, "--ignore-user-config")
            codex_model = _codex_model_arg(model)
            if codex_model:
                command[2:2] = ["--model", codex_model]
            try:
                result = subprocess.run(
                    command,
                    cwd=tmp_dir,
                    input=prompt,
                    capture_output=True, text=True, timeout=effective_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMTimeoutError(
                    f"codex exec timed out after {effective_timeout}s"
                ) from exc

            try:
                with open(tmp_path, encoding="utf-8") as f:
                    response = f.read()
            except FileNotFoundError:
                response = ""

            if response.strip():
                return response
            if result.returncode != 0:
                raise RuntimeError(f"codex exec failed: {result.stderr[:300]}")
            return response


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _codex_model_arg(model: str) -> str:
    """Return a Codex CLI model override, avoiding Claude model names."""
    override = os.environ.get(CODEX_MODEL_ENV, "").strip()
    if override:
        return override
    model = (model or "").strip()
    if not model or model == DEFAULT_MODEL or model.startswith("claude-"):
        return ""
    return model


class AnthropicAPI:
    """Anthropic SDK (API key required). Default for CI."""

    def complete(self, system: str, user: str, model: str, timeout: int,
                 temperature: float = 0.0) -> str:
        try:
            import anthropic
        except ImportError:
            raise RuntimeError(
                "anthropic package not installed. Run: pip install anthropic"
            )

        api_key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_API_KEY")
        client = (
            anthropic.Anthropic(api_key=api_key, timeout=float(timeout))
            if api_key
            else anthropic.Anthropic(timeout=float(timeout))
        )
        message = client.messages.create(
            model=model,
            max_tokens=4096,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return message.content[0].text


class HTTPFallback:
    """Raw HTTP via requests (fallback if SDK not installed)."""

    def complete(self, system: str, user: str, model: str, timeout: int,
                 temperature: float = 0.0) -> str:
        try:
            import requests as req_lib
        except ImportError:
            raise RuntimeError(
                "Neither anthropic SDK nor requests installed. "
                "Install one: pip install anthropic"
            )

        api_key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY or CLAUDE_API_KEY not set")

        resp = req_lib.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": 4096,
                "temperature": temperature,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            },
            timeout=timeout,
        )

        if resp.status_code != 200:
            raise RuntimeError(f"Claude API error {resp.status_code}: {resp.text[:300]}")

        return resp.json()["content"][0]["text"]


# ---------------------------------------------------------------------------
# CLI availability check
# ---------------------------------------------------------------------------

def _cli_available() -> bool:
    """Check if claude CLI is available on PATH."""
    from cli_utils import cli_available
    return cli_available()


def _codex_cli_available() -> bool:
    """Check if codex CLI is available on PATH."""
    import shutil
    return bool(shutil.which("codex"))


def _sdk_available() -> bool:
    """Check if anthropic SDK is importable."""
    try:
        import anthropic  # noqa: F401
        return True
    except ImportError:
        return False


def _requests_available() -> bool:
    """Check if requests library is importable."""
    try:
        import requests  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------

def get_backend(preference: str = "auto") -> LLMBackend:
    """Select LLM backend.

    preference:
      "auto"      — CLI available → ClaudeCLI, else AnthropicAPI, else HTTPFallback
      "cli"       — ClaudeCLI (fail if unavailable)
      "api"       — AnthropicAPI (require SDK or fall back to HTTP)
      "codex-cli" — CodexCLI (fail if codex CLI unavailable)
    """
    if preference == "codex-cli":
        if not _codex_cli_available():
            raise RuntimeError(
                "codex CLI not available on PATH. "
                "Install: npm install -g @openai/codex"
            )
        return CodexCLI()

    if preference == "cli":
        if not _cli_available():
            raise RuntimeError("claude CLI not available on PATH")
        return ClaudeCLI()

    if preference == "api":
        if _sdk_available():
            return AnthropicAPI()
        if _requests_available():
            return HTTPFallback()
        raise RuntimeError(
            "No API backend available. Install: pip install anthropic"
        )

    # auto: CLI → SDK → HTTP
    if _cli_available():
        return ClaudeCLI()
    if _sdk_available():
        return AnthropicAPI()
    if _requests_available():
        return HTTPFallback()

    raise RuntimeError(
        "No LLM backend available. Install 'anthropic' package or "
        "ensure 'claude' CLI is on PATH."
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def call_llm(
    system: str,
    user: str,
    *,
    model: str = DEFAULT_MODEL,
    backend: str = "auto",
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = 0,
    temperature: float = 0.0,
) -> str:
    """Call LLM. Single entry point for all delta-lint LLM calls.

    Args:
        system: System prompt.
        user: User prompt.
        model: Model identifier.
        backend: "auto" (CLI→API), "cli", "api", or "codex-cli".
        timeout: Seconds per attempt.
        retries: Retry count on failure (exponential backoff: 1s, 2s, 4s...).
                 detector uses retries=2. Others default to 0.
        temperature: Sampling temperature (0.0 = deterministic).

    Returns:
        LLM response text.

    Raises:
        RuntimeError: If all backends/retries exhausted.
    """
    be = get_backend(backend)

    for attempt in range(retries + 1):
        try:
            return be.complete(system, user, model, timeout, temperature)
        except LLMTimeoutError:
            # Repeating a full CLI deadline turns one slow call into a 6-30
            # minute apparent hang. Let the caller report the timeout instead.
            raise
        except Exception as exc:
            if attempt < retries:
                wait = 2 ** attempt  # 1s, 2s, 4s...
                print(
                    f"  [retry] LLM call failed ({exc}), "
                    f"retrying in {wait}s... ({attempt + 1}/{retries})",
                    file=sys.stderr,
                )
                time.sleep(wait)
            else:
                raise
