"""The model shown in logs is the one that actually answered."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import cache
import llm


CLI_ENVELOPE = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "00000000-0000-0000-0000-000000000000",
    "result": "[]",
    "modelUsage": {
        # Claude Code's own helper calls on a lighter model
        "claude-haiku-4-5-20251001": {"inputTokens": 897, "outputTokens": 8},
        "claude-fable-5-1": {
            "inputTokens": 2, "outputTokens": 4,
            "cacheReadInputTokens": 29902, "cacheCreationInputTokens": 12204,
        },
    },
}

CODEX_BANNER = """OpenAI Codex v0.153.4
--------
workdir: /tmp/delta-lint-codex-x
model: gpt-test-codex
provider: openai
--------
user
config:
model: not-the-banner
"""


@pytest.fixture(autouse=True)
def clean_used_models(monkeypatch):
    monkeypatch.setattr(llm, "_USED_MODELS", {})


def test_claude_cli_output_is_split_into_text_and_main_model():
    text, model = llm._parse_claude_cli_output(json.dumps(CLI_ENVELOPE) + "\n")

    assert text == "[]"
    assert model == "claude-fable-5-1"


def test_claude_cli_envelope_is_found_among_extra_lines():
    stdout = "hook: SessionStart\n" + json.dumps(CLI_ENVELOPE) + "\nhook: done\n"

    assert llm._parse_claude_cli_output(stdout) == ("[]", "claude-fable-5-1")


@pytest.mark.parametrize("stdout", [
    "plain text answer\n",
    '{"findings": []}\n',
    '{"type": "result", "note": "an answer, not the CLI envelope"}\n',
])
def test_claude_cli_non_envelope_output_is_returned_unchanged(stdout):
    assert llm._parse_claude_cli_output(stdout) == (stdout, "")


def test_claude_cli_records_the_model_that_answered(monkeypatch):
    recorded = {}

    def fake_run(command, **kwargs):
        recorded["command"] = command
        return SimpleNamespace(stdout=json.dumps(CLI_ENVELOPE), stderr="", returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    response = llm.ClaudeCLI().complete(
        "system", "user", model="claude-sonnet-4-20250514", timeout=1,
    )

    assert response == "[]"
    assert recorded["command"][-2:] == ["--output-format", "json"]
    # The user's own default model is used: the requested one is not passed on.
    assert "--model" not in recorded["command"]
    assert llm.used_models() == ["claude-fable-5-1"]
    assert llm.used_model_label("claude-sonnet-4-20250514", "cli") == "claude-fable-5-1"


def test_claude_cli_plain_text_output_still_works(monkeypatch):
    def fake_run(command, **kwargs):
        return SimpleNamespace(stdout="[]\n", stderr="", returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    assert llm.ClaudeCLI().complete("system", "user", model="x", timeout=1) == "[]\n"
    assert llm.used_models() == []


def test_codex_banner_model_ignores_the_echoed_prompt():
    assert llm._codex_banner_model(CODEX_BANNER) == "gpt-test-codex"
    assert llm._codex_banner_model("model: not-a-banner\n") == ""
    assert llm._codex_banner_model("") == ""


def test_codex_cli_records_the_banner_model(monkeypatch):
    def fake_run(command, **kwargs):
        output_path = command[command.index("--output-last-message") + 1]
        Path(output_path).write_text("[]", encoding="utf-8")
        return SimpleNamespace(stdout="", stderr=CODEX_BANNER, returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    llm.CodexCLI().complete("system", "user", model="ignored", timeout=600)

    assert llm.used_models() == ["gpt-test-codex"]


def test_label_before_any_call_depends_on_backend():
    # The CLI backends run on the user's default model, unknown until a call.
    assert llm.used_model_label("claude-sonnet-4-20250514", "cli") == ""
    assert llm.used_model_label("claude-sonnet-4-20250514", "codex-cli") == ""
    # The API backend sends the configured model as-is.
    assert llm.used_model_label("some-model", "api") == "some-model"


def test_cache_keeps_the_model_that_answered(tmp_path):
    cache.save_cached_findings(
        str(tmp_path), "abc123", [],
        model="claude-sonnet-4-20250514", backend="cli",
        model_used="claude-fable-5-1",
    )

    assert cache.get_cached_model_used(str(tmp_path), "abc123") == "claude-fable-5-1"


def test_cache_entry_without_recorded_model_is_unknown(tmp_path):
    cache.save_cached_findings(str(tmp_path), "old", [], model="x", backend="cli")
    cache_file = cache._cache_dir(str(tmp_path)) / "old.json"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    del data["model_used"]
    cache_file.write_text(json.dumps(data), encoding="utf-8")

    assert cache.get_cached_model_used(str(tmp_path), "old") == ""
    assert cache.get_cached_model_used(str(tmp_path), "missing") == ""
