"""LLM backend abstraction — single source of truth for all LLM calls.

All detection/verification/fix-generation calls go through call_llm().
Backends: ClaudeCLI ($0, subscription) → AnthropicAPI (SDK) → HTTPFallback (requests).
         CodexCLI (OpenAI Codex CLI, per-user opt-in via ~/.delta-lint/config.json).

Thread-safe: safe to call from ThreadPoolExecutor (deep_verifier).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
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
# Used-model tracking
# ---------------------------------------------------------------------------
# The CLI backends run on the model the user has configured in Claude Code or
# Codex, not on the `model` argument. Record what actually answered so logs
# show the real model instead of the requested one.

_USED_MODELS: dict[str, int] = {}
_USED_MODELS_LOCK = threading.Lock()


def _record_used_model(model: str) -> None:
    model = (model or "").strip()
    if not model:
        return
    with _USED_MODELS_LOCK:
        _USED_MODELS[model] = _USED_MODELS.get(model, 0) + 1


def used_models() -> list[str]:
    """Models that answered LLM calls in this process, most used first."""
    with _USED_MODELS_LOCK:
        counts = dict(_USED_MODELS)
    return sorted(counts, key=lambda name: -counts[name])


def used_model_label(configured: str = "", backend: str = "auto") -> str:
    """Model name to show in logs and progress output.

    Returns the model(s) that actually answered. When no call has been made,
    only the API backend has a known model (it sends `configured` as-is); the
    CLI backends return "" because their model is the user's own default.
    """
    models = used_models()
    if models:
        return ", ".join(models)
    return configured if backend == "api" else ""


def _parse_claude_cli_output(stdout: str) -> tuple[str, str]:
    """Split `claude -p --output-format json` output into (text, model).

    Returns (stdout, "") when stdout is not the JSON result envelope, so plain
    text output is handled exactly as before.
    """
    envelope = _find_cli_result_envelope(stdout)
    if envelope is None:
        return stdout, ""
    text = envelope.get("result")
    return (text if isinstance(text, str) else ""), _main_model(envelope.get("modelUsage"))


def _find_cli_result_envelope(stdout: str) -> dict | None:
    # Normally stdout is exactly one JSON object. Each line is also tried in
    # case a hook wrote extra lines around it.
    candidates = [stdout.strip()] + [line.strip() for line in reversed(stdout.splitlines())]
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("type") == "result" and "session_id" in data:
            return data
    return None


def _main_model(model_usage) -> str:
    """Pick the model that answered from the CLI's per-model usage.

    Claude Code also makes small helper calls on a lighter model, so the entry
    with the most tokens is the one that handled the prompt.
    """
    if not isinstance(model_usage, dict) or not model_usage:
        return ""

    token_keys = (
        "inputTokens", "outputTokens",
        "cacheReadInputTokens", "cacheCreationInputTokens",
    )

    def total_tokens(name: str) -> int:
        usage = model_usage.get(name)
        if not isinstance(usage, dict):
            return 0
        values = (usage.get(key) for key in token_keys)
        return sum(value for value in values if isinstance(value, (int, float)))

    return max(model_usage, key=total_tokens)


def _codex_banner_model(stderr: str) -> str:
    """Read the model from the banner `codex exec` prints before the prompt.

    Only the banner (between the first two dashed lines) is searched: the
    prompt is echoed after it and may contain `model:` lines of its own.
    """
    banner: list[str] = []
    dashed_lines = 0
    for line in (stderr or "").splitlines():
        stripped = line.strip()
        if stripped and set(stripped) == {"-"}:
            dashed_lines += 1
            if dashed_lines == 2:
                break
            continue
        if dashed_lines == 1:
            banner.append(stripped)
    if dashed_lines < 2:
        return ""
    for line in banner:
        key, _, value = line.partition(":")
        if key.strip() == "model" and value.strip():
            return value.strip()
    return ""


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
        # --output-format json: 応答本文に加えて、実際に応答したモデルが返る。
        # `model` 引数は claude -p に渡していない（利用者の既定モデルで動く）ため、
        # ログに出すモデル名はここで拾う。
        result = subprocess.run(
            ["claude", "-p", "--strict-mcp-config", "--output-format", "json"],
            input=prompt,
            capture_output=True, text=True, timeout=timeout,
        )
        combined_output = f"{result.stdout}\n{result.stderr}"
        if _looks_like_auth_failure(combined_output):
            raise RuntimeError(f"claude -p authentication failed: {combined_output[:300]}")
        text, used_model = _parse_claude_cli_output(result.stdout)
        # Hook failures (e.g. SessionEnd) cause non-zero exit even when output is valid
        if text.strip():
            _record_used_model(used_model)
            return text
        if result.returncode != 0:
            raise RuntimeError(f"claude -p failed: {result.stderr[:300]}")
        return text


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
                _record_used_model(_codex_banner_model(result.stderr) or codex_model)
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
