"""
Verification layer for delta-lint (Phase 2 of two-stage pipeline).

Phase 1 (detector.py): Broad detection — prioritizes recall over precision.
Phase 2 (this file):   Strict verification — rejects false positives.

The verifier receives raw findings + source code context, then asks the LLM
to confirm or reject each finding with a reason and confidence score.

Design decisions:
- All findings are batched into ONE LLM call (not per-finding)
- Same backend fallback as detector.py: cli ($0) → api (pay-per-use)
- confidence < threshold → rejected (default threshold: 0.7)
- Rejected findings are returned separately for logging, not discarded
"""

import json
from pathlib import Path

from llm import call_llm
from retrieval import ModuleContext


# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------

PROMPT_DIR = Path(__file__).parent / "prompts"


def _load_verify_prompt() -> str:
    """Load the verification system prompt from prompts/verify.md."""
    return (PROMPT_DIR / "verify.md").read_text(encoding="utf-8")


def _build_verify_user_prompt(findings: list[dict], context: ModuleContext) -> str:
    """Build user prompt with findings to verify + source code context."""
    parts = [
        "## Findings to Verify\n\n",
        "```json\n",
        json.dumps(findings, indent=2, ensure_ascii=False),
        "\n```\n\n",
        "## Source Code\n\n",
        context.to_prompt_string(),
    ]
    return "".join(parts)




# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------

def _parse_verdicts(raw: str) -> list[dict]:
    """Parse LLM response into list of verdict dicts."""
    import re

    text = raw.strip()

    # Extract JSON from markdown code block
    if "```" in text:
        match = re.search(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL)
        if match:
            text = match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return parsed
    except json.JSONDecodeError:
        pass

    # Try to find JSON array in the text
    bracket_start = text.find("[")
    bracket_end = text.rfind("]")
    if bracket_start >= 0 and bracket_end > bracket_start:
        try:
            parsed = json.loads(text[bracket_start:bracket_end + 1])
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass

    return []


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def verify_findings(
    findings: list[dict],
    context: ModuleContext,
    model: str = "claude-sonnet-4-20250514",
    backend: str = "cli",
    confidence_threshold: float = 0.7,
    verbose: bool = False,
) -> tuple[list[dict], list[dict], dict]:
    """Verify findings from Phase 1 detection.

    Args:
        findings: Raw findings from detect()
        context: ModuleContext with source code
        model: Model identifier
        backend: "cli" ($0) or "api" (pay-per-use)
        confidence_threshold: Min confidence to accept (default 0.7)
        verbose: Print progress to stderr

    Returns:
        (accepted, rejected, meta)
        - accepted: Findings that passed verification, plus explicitly unverified
          findings when verification could not run.
        - rejected: Findings that failed verification (with _verify_reason)
        - meta: {"total", "confirmed", "rejected", "unverified", "verdicts": [...]}
    """
    if not findings:
        return [], [], {"total": 0, "confirmed": 0, "rejected": 0, "unverified": 0, "verdicts": []}

    # Skip parse_error findings — they can't be verified
    verifiable = [f for f in findings if not f.get("parse_error")]
    unverified = [f for f in findings if f.get("parse_error")]
    for f in unverified:
        f["_verification_status"] = "unverified"
        f["_verify_verdict"] = "unverified"
        f["_verify_confidence"] = 0.0
        f["_verify_reason"] = "finding could not be parsed, so verifier did not evaluate it"

    if not verifiable:
        return unverified, [], {
            "total": len(findings), "confirmed": 0,
            "rejected": 0, "unverified": len(unverified), "verdicts": [],
        }

    system_prompt = _load_verify_prompt()
    user_prompt = _build_verify_user_prompt(verifiable, context)

    if verbose:
        import sys
        print(f"  Verifying {len(verifiable)} finding(s)...", file=sys.stderr)

    # Call LLM (graceful degradation: pass all through if no backend)
    try:
        raw = call_llm(system_prompt, user_prompt, model=model, backend=backend)
    except RuntimeError:
        if verbose:
            import sys
            print("  No LLM backend for verification — marking unverified", file=sys.stderr)
        for finding in findings:
            finding["_verification_status"] = "unverified"
            finding["_verify_verdict"] = "unverified"
            finding["_verify_confidence"] = 0.0
            finding["_verify_reason"] = "verification skipped: no LLM backend available"
            finding["_verify_skipped"] = True
        return findings, [], {
            "total": len(findings), "confirmed": 0,
            "rejected": 0, "unverified": len(findings), "verdicts": [], "skipped": True,
        }

    verdicts = _parse_verdicts(raw)

    # Build verdict lookup by index
    verdict_map: dict[int, dict] = {}
    for v in verdicts:
        idx = v.get("index")
        if idx is not None:
            verdict_map[idx] = v

    accepted = list(unverified)
    rejected = []

    for i, finding in enumerate(verifiable):
        v = verdict_map.get(i)
        if v is None:
            finding["_verification_status"] = "rejected"
            finding["_verify_verdict"] = "missing_verdict"
            finding["_verify_confidence"] = 0.0
            finding["_verify_reason"] = "verifier did not return a verdict for this finding"
            rejected.append(finding)
            continue

        verdict = v.get("verdict", "").lower()
        confidence = float(v.get("confidence", 0))

        if verdict == "confirmed" and confidence >= confidence_threshold:
            finding["_verification_status"] = "confirmed"
            finding["_verify_verdict"] = "confirmed"
            finding["_verify_confidence"] = confidence
            finding["_verify_reason"] = v.get("reason", "")

            # --- Certainty: double-check rule ---
            # LLM verifier's own certainty assessment
            verifier_certainty = v.get("certainty", "uncertain")
            det_severity = finding.get("severity", "low")

            # definite requires BOTH: detection=high AND verify=definite+confidence>=0.85
            if (verifier_certainty == "definite"
                    and det_severity == "high"
                    and confidence >= 0.85):
                final_certainty = "definite"
            elif verifier_certainty in ("definite", "probable") and confidence >= 0.6:
                final_certainty = "probable"
            else:
                final_certainty = "uncertain"

            tax = finding.get("taxonomies") or {}
            tax["certainty"] = final_certainty
            if v.get("reproducibility"):
                tax["reproducibility"] = v["reproducibility"]
            finding["taxonomies"] = tax

            accepted.append(finding)
        else:
            finding["_verification_status"] = "rejected"
            finding["_verify_verdict"] = verdict
            finding["_verify_confidence"] = confidence
            finding["_verify_reason"] = v.get("reason", "")
            rejected.append(finding)

    meta = {
        "total": len(findings),
        "confirmed": sum(1 for f in accepted if f.get("_verification_status") == "confirmed"),
        "rejected": len(rejected),
        "unverified": sum(1 for f in accepted if f.get("_verification_status") == "unverified"),
        "verdicts": verdicts,
    }

    if verbose:
        import sys
        print(f"  Verified: {meta['confirmed']} confirmed, "
              f"{meta['rejected']} rejected, "
              f"{meta.get('unverified', 0)} unverified", file=sys.stderr)

    return accepted, rejected, meta
