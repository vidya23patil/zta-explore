"""Parse structured LLM judge responses."""

from __future__ import annotations

import json
import re

from zta.orchestration.models import JobProfile, Placement, ResourceDecision


def parse_llm_decision_json(text: str, profile: JobProfile) -> ResourceDecision:
    """Parse LLM JSON object into ResourceDecision (strict fields)."""
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        raise ValueError("no JSON object in LLM response")
    data = json.loads(m.group(0))
    placement = str(data.get("placement", "local")).lower()
    if placement not in ("local", "lsf"):
        placement = "local"
    return ResourceDecision(
        placement=Placement(placement),
        cores=int(data.get("cores", 1)),
        memory_mb=int(data.get("memory_mb", 4096)),
        queue_key=str(data.get("queue_key", "spectre")),
        bsub_queue=str(data.get("bsub_queue", "") or ""),
        scenario=str(data.get("scenario", "sync_wait")),
        runtime_limit_min=data.get("runtime_limit_min"),
        res_req=str(data.get("res_req", "") or ""),
        rationale=str(data.get("rationale", "")),
        confidence=float(data.get("confidence", 0.5)),
        judged_by="llm",
        profile_signature=profile.signature(),
    ).clamp(profile)
