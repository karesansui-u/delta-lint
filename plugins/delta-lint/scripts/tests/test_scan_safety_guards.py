from pathlib import Path
from types import SimpleNamespace

import pytest

import cache
import llm


def test_claude_cli_auth_failure_stdout_is_not_returned(monkeypatch):
    def fake_run(*args, **kwargs):
        return SimpleNamespace(
            stdout="Not logged in · Please run /login\n",
            stderr="",
            returncode=1,
        )

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="authentication failed"):
        llm.ClaudeCLI().complete("system", "user", model="ignored", timeout=1)


def test_codex_cli_isolated_and_latency_bounded(monkeypatch):
    recorded = {}

    def fake_run(command, **kwargs):
        recorded["command"] = command
        recorded.update(kwargs)
        output_path = command[command.index("--output-last-message") + 1]
        Path(output_path).write_text("[]", encoding="utf-8")
        return SimpleNamespace(stdout="[]", stderr="", returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    response = llm.CodexCLI().complete(
        "system prompt", "user prompt", model="ignored", timeout=600,
    )

    assert response == "[]"
    assert recorded["timeout"] == llm.CODEX_CLI_TIMEOUT
    assert Path(recorded["cwd"]).is_absolute()
    assert "--ignore-user-config" not in recorded["command"]
    assert "--ignore-rules" in recorded["command"]
    assert "--ephemeral" in recorded["command"]
    assert "--skip-git-repo-check" in recorded["command"]
    assert 'model_reasoning_effort="xhigh"' in recorded["command"]
    assert "Do not call tools or inspect the workspace" in recorded["input"]


def test_codex_cli_can_ignore_user_config_and_use_model_override(monkeypatch):
    recorded = {}

    def fake_run(command, **kwargs):
        recorded["command"] = command
        output_path = command[command.index("--output-last-message") + 1]
        Path(output_path).write_text("[]", encoding="utf-8")
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    monkeypatch.setenv(llm.CODEX_IGNORE_USER_CONFIG_ENV, "1")
    monkeypatch.setenv(llm.CODEX_MODEL_ENV, "gpt-test")

    response = llm.CodexCLI().complete(
        "system prompt", "user prompt", model="ignored", timeout=600,
    )

    assert response == "[]"
    assert recorded["command"][2:6] == [
        "--model", "gpt-test", "--ignore-user-config", "--ignore-rules",
    ]


def test_codex_cli_timeout_is_not_retried(monkeypatch):
    calls = 0

    class SlowBackend:
        def complete(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            raise llm.LLMTimeoutError("codex exec timed out")

    monkeypatch.setattr(llm, "get_backend", lambda backend: SlowBackend())

    with pytest.raises(llm.LLMTimeoutError, match="timed out"):
        llm.call_llm("system", "user", backend="codex-cli", retries=2)

    assert calls == 1


def test_codex_cli_wraps_subprocess_timeout(monkeypatch):
    def fake_run(command, **kwargs):
        raise llm.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    with pytest.raises(llm.LLMTimeoutError, match=f"timed out after {llm.CODEX_CLI_TIMEOUT}s"):
        llm.CodexCLI().complete(
            "system prompt", "user prompt", model="ignored", timeout=600,
        )


def test_cache_hash_includes_llm_options():
    files = [{"path": "src/a.py", "content": "print('same')"}]

    claude_hash = cache.compute_context_hash(
        files, [], options={"backend": "cli", "model": "claude-sonnet-4-20250514"},
    )
    codex_hash = cache.compute_context_hash(
        files, [], options={"backend": "codex-cli", "model": "claude-sonnet-4-20250514"},
    )

    assert claude_hash != codex_hash


def test_batched_scopes_propagate_dry_run_to_child_scans():
    source = (Path(__file__).resolve().parents[1] / "cmd_scan.py").read_text(encoding="utf-8")

    # PR, wide, smart, and oversized diff scans all shell out to child scans.
    # Each path must pass --dry-run through, otherwise a parent dry-run can make
    # real LLM calls.
    assert source.count('cmd.append("--dry-run")') >= 4
