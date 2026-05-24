import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

import verifier
from findings import Finding, add_finding, list_findings, status_from_verification


class TinyContext:
    def to_prompt_string(self) -> str:
        return "### src/a.py\n```\nprint('x')\n```"


def test_verifier_missing_index_is_rejected(monkeypatch):
    findings = [
        {"severity": "high", "contradiction": "a"},
        {"severity": "high", "contradiction": "b"},
    ]

    monkeypatch.setattr(
        verifier,
        "call_llm",
        lambda *args, **kwargs: '[{"index": 0, "verdict": "confirmed", "confidence": 0.9, "certainty": "definite", "reason": "ok"}]',
    )

    accepted, rejected, meta = verifier.verify_findings(findings, TinyContext())

    assert len(accepted) == 1
    assert len(rejected) == 1
    assert rejected[0]["_verify_verdict"] == "missing_verdict"
    assert rejected[0]["_verification_status"] == "rejected"
    assert meta["confirmed"] == 1
    assert meta["rejected"] == 1


def test_verifier_backend_failure_marks_unverified(monkeypatch):
    findings = [{"severity": "medium", "contradiction": "candidate"}]

    def fail(*args, **kwargs):
        raise RuntimeError("no backend")

    monkeypatch.setattr(verifier, "call_llm", fail)

    accepted, rejected, meta = verifier.verify_findings(findings, TinyContext())

    assert rejected == []
    assert len(accepted) == 1
    assert accepted[0]["_verification_status"] == "unverified"
    assert accepted[0]["_verify_skipped"] is True
    assert meta["confirmed"] == 0
    assert meta["unverified"] == 1
    assert meta["skipped"] is True


@pytest.mark.parametrize(
    ("finding", "expected"),
    [
        (
            {
                "_verification_status": "confirmed",
                "_verify_verdict": "confirmed",
                "_verify_confidence": 0.92,
                "taxonomies": {"certainty": "definite"},
            },
            "confirmed",
        ),
        (
            {
                "_verification_status": "confirmed",
                "_verify_verdict": "confirmed",
                "_verify_confidence": 0.75,
                "taxonomies": {"certainty": "probable"},
            },
            "suspicious",
        ),
        ({"_verification_status": "unverified", "_verify_verdict": "unverified"}, "unverified"),
        ({"_verification_status": "rejected", "_verify_verdict": "rejected"}, "false_positive"),
        ({"_verification_status": "rejected", "_verify_verdict": "missing_verdict"}, "rejected"),
        ({"_verification_status": "rejected", "_verify_verdict": "confirmed", "_verify_confidence": 0.2}, "rejected"),
    ],
)
def test_status_from_verification(finding, expected):
    assert status_from_verification(finding) == expected


def test_same_finding_id_can_append_rejected_status_event(tmp_path):
    first = Finding(
        id="dl-same",
        repo="repo",
        file="src/a.py",
        severity="high",
        pattern="④",
        title="Guard mismatch",
        status="found",
    )
    second = Finding(
        id="dl-same",
        repo="repo",
        file="src/a.py",
        severity="high",
        pattern="④",
        title="Guard mismatch",
        status="false_positive",
        verification_status="rejected",
        verification_reason="not a real contradiction",
    )

    add_finding(tmp_path, first)
    add_finding(tmp_path, second)

    latest = list_findings(tmp_path)
    assert len(latest) == 1
    assert latest[0]["status"] == "false_positive"
    assert latest[0]["verification_reason"] == "not a real contradiction"
