"""Token-gated Exception Plane activities.

Prefer rule-based classification when patterns match (0 tokens).
Optional small-LLM path only when rules cannot classify and ENABLE_LLM=1.
"""

from __future__ import annotations

import os
import re
from typing import Any

from temporalio import activity

from zta.exception.log_sanitizer import sanitize_eda_log
from zta.models import EdaErrorType, LogAnalysis

# Deterministic classifiers — no tokens
_RULES: list[tuple[re.Pattern[str], EdaErrorType, str, str, bool]] = [
    (
        re.compile(r"singular\s+matrix", re.I),
        EdaErrorType.SINGULAR_MATRIX,
        "DC operating point failed: singular matrix (often floating node or missing path to ground).",
        "Inject gmin/rbleed on floating nets; check disconnected terminals; verify bias nets.",
        True,
    ),
    (
        re.compile(r"timestep\s+too\s+small", re.I),
        EdaErrorType.TIMESTEP_TOO_SMALL,
        "Transient rejected: internal timestep too small.",
        "Relax reltol/vabstol; check abrupt switches; add realistic parasitics / series R.",
        True,
    ),
    (
        re.compile(r"non[\s-]?converg", re.I),
        EdaErrorType.NONCONVERGENCE,
        "Newton/DC non-convergence.",
        "Homer / source stepping; better IC; check positive feedback in bias loops.",
        True,
    ),
    (
        re.compile(r"floating\s+node\s*[:=]?\s*(\w+)?", re.I),
        EdaErrorType.FLOATING_NODE,
        "Floating node detected in topology.",
        "Connect net to known bias or ground via high-Z; fix schematic connectivity.",
        True,
    ),
    (
        re.compile(r"(cannot\s+find\s+model|missing\s+model|unresolved\s+model)", re.I),
        EdaErrorType.MISSING_MODEL,
        "PDK/model library missing or unresolved cell model.",
        "Fix model path / include cards; verify PDK installation and corner decks.",
        False,
    ),
    (
        re.compile(r"SPECTRE-132|input file has been re-specified", re.I),
        EdaErrorType.UNKNOWN,
        "Spectre 21.1 rejected CLI -param (input re-specified as KEY=VAL).",
        "Bake parameters into the netlist (@@PARAM@@ template or rewrite parameters line); never use -param X=Y.",
        True,
    ),
    (
        re.compile(r"Remote command timed out", re.I),
        EdaErrorType.UNKNOWN,
        "Remote Spectre/SSH command timed out (sim may still be running).",
        "Increase timeout_s (e.g. 3600); check licence contention; verify spectre.out progress.",
        True,
    ),
    (
        re.compile(r"XSTRM-\d+|Translation failed|OPEN_FAILED", re.I),
        EdaErrorType.UNKNOWN,
        "Stream-in / GDS translation failed early (do not wait full poll timeout).",
        "Stage inputs with upload_file; poll tool log for terminal failure markers each iteration.",
        False,
    ),
    (
        re.compile(r"modal|dialog|CIW.*block", re.I),
        EdaErrorType.UNKNOWN,
        "Virtuoso SKILL channel may be blocked by a modal GUI dialog.",
        "Run dismiss-dialog / list-windows (virtuoso-bridge X11 path) then retry SKILL.",
        True,
    ),
    (
        re.compile(r"\bLVS\b.*\b(fail|error|mismatch)", re.I),
        EdaErrorType.LVS_FAIL,
        "Layout vs schematic mismatch.",
        "Review LVS report connectivity; check device finger/multiplicity mapping.",
        False,
    ),
    (
        re.compile(r"\bDRC\b.*\b(fail|error|violation)", re.I),
        EdaErrorType.DRC_FAIL,
        "Design rule check failures.",
        "Run DRC deck summary; fix spacing/width/enclosure violations.",
        False,
    ),
]


def _rule_classify(sanitized: str, stage: str) -> LogAnalysis | None:
    floating_nets = re.findall(r"Net_\w+", sanitized, flags=re.I)
    for pattern, etype, summary, fix, recoverable in _RULES:
        if pattern.search(sanitized):
            # Prefer FLOATING_NODE detail when both singular + floating present
            if etype == EdaErrorType.SINGULAR_MATRIX and floating_nets:
                return LogAnalysis(
                    error_type=EdaErrorType.SINGULAR_MATRIX,
                    summary=f"{summary} Likely nets: {', '.join(sorted(set(floating_nets)))}.",
                    suggested_fix=fix,
                    floating_nets=sorted(set(floating_nets)),
                    recoverable=recoverable,
                    raw_excerpt=sanitized[:1500],
                )
            return LogAnalysis(
                error_type=etype,
                summary=summary + (f" (stage={stage})" if stage else ""),
                suggested_fix=fix,
                floating_nets=sorted(set(floating_nets)),
                recoverable=recoverable,
                raw_excerpt=sanitized[:1500],
            )
    return None


def _llm_classify(sanitized: str, stage: str) -> LogAnalysis:
    """Optional small-LLM path — only when rules miss and explicitly enabled.

    Production: call SLM with strict JSON schema, max_tokens≈512.
    Default: return UNKNOWN without network I/O (keeps CI token-free).
    """
    if os.environ.get("ZTA_ENABLE_LLM", "").lower() not in ("1", "true", "yes"):
        return LogAnalysis(
            error_type=EdaErrorType.UNKNOWN,
            summary=f"Unclassified EDA failure at stage={stage}; LLM disabled.",
            suggested_fix="Enable ZTA_ENABLE_LLM and wire SLM, or extend rule pack.",
            recoverable=False,
            raw_excerpt=sanitized[:1500],
        )

    # Placeholder for provider SDK (openai/anthropic/spacexai). Keep dependency optional.
    try:
        # Intentionally minimal: real deployments inject a client.
        from zta.exception.llm_client import classify_with_llm  # type: ignore

        return classify_with_llm(sanitized, stage=stage)
    except Exception as exc:  # noqa: BLE001
        return LogAnalysis(
            error_type=EdaErrorType.UNKNOWN,
            summary=f"LLM classify failed: {exc}",
            suggested_fix="Inspect sanitized log manually.",
            recoverable=False,
            raw_excerpt=sanitized[:1500],
        )


@activity.defn
async def classify_eda_log_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Sanitize → rule classify → optional LLM. Token-gated entry point."""
    raw_log = payload.get("raw_log") or ""
    stage = payload.get("stage") or "UNKNOWN"
    max_chars = int(payload.get("max_chars") or 4000)

    cleaned = sanitize_eda_log(raw_log, max_chars=max_chars)
    activity.logger.warning(
        "exception_plane stage=%s lines %d->%d reduction=%.0f%% truncated=%s",
        stage,
        cleaned.original_lines,
        cleaned.kept_lines,
        cleaned.reduction_ratio * 100,
        cleaned.truncated,
    )

    analysis = _rule_classify(cleaned.text, stage)
    if analysis is None:
        activity.logger.warning("rules missed; considering token-gated LLM")
        analysis = _llm_classify(cleaned.text, stage)
    else:
        activity.logger.info(
            "classified via rules error_type=%s (0 tokens)", analysis.error_type
        )

    return analysis.model_dump()
