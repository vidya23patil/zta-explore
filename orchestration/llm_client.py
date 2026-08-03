"""Optional LLM client for resource judgment only.

Never send netlists or waveforms. Profile is scalar metadata only.
Live LSF state is passed as a slim bqueues snapshot.
"""

from __future__ import annotations

import json
import os
from typing import Any

from zta.orchestration.lsf_snapshot import ClusterSnapshot
from zta.orchestration.models import JobProfile, ResourceDecision
from zta.orchestration.parse import parse_llm_decision_json

SYSTEM_PROMPT = """You are an LSF/local job placement judge for Analog EDA (ZTA).
Decide ONLY:
  - placement: "local" or "lsf"
  - cores: integer
  - memory_mb: integer
  - queue_key: ZTA logical key: interactive|spectre|spectre_pvt|pex|optimize
  - bsub_queue: optional physical LSF queue name from the live cluster snapshot
  - scenario: sync_wait|async_submit|parallel_fanout|dependency_chain|pex_sync|interactive_sync
  - runtime_limit_min: integer minutes or null
  - rationale: one short sentence
  - confidence: 0..1

Rules:
- Prefer local for tiny/short jobs (small device_count, short runtime, migrate, kg_push).
- Prefer LSF for large tran/pss/noise, PEX/LVS/DRC, multi-corner, heavy parasitics.
- Respect max_cores and max_memory_mb.
- When placement=lsf, pick bsub_queue from cluster.queues that is open_active.
- Prefer lower load_score / lower pend among suitable queues.
- Prefer queues whose zta_keys or name match the job (spectre, pex, …).
- Do NOT invent queue names that are absent from the snapshot (unless snapshot is empty).
- Do NOT invent netlist content. Use only the JSON profile + cluster snapshot.
- Reply with a single JSON object, no markdown.
"""


def judge_resources_with_llm(
    profile: JobProfile,
    *,
    cluster: ClusterSnapshot | None = None,
) -> ResourceDecision:
    """Call configured chat API; raise on failure so caller can fallback."""
    user: dict[str, Any] = {
        "profile": profile.model_dump(mode="json"),
        "site_logical_queues": ["interactive", "spectre", "spectre_pvt", "pex", "optimize"],
    }
    if cluster is not None:
        user["cluster"] = cluster.slim_for_llm()
    else:
        user["cluster"] = None

    raw = _chat(SYSTEM_PROMPT, json.dumps(user))
    return parse_llm_decision_json(raw, profile)


def _chat(system: str, user: str) -> str:
    """Provider hook. Default: OpenAI-compatible if OPENAI_API_KEY set."""
    canned = os.environ.get("ZTA_LLM_JUDGE_CANNED_JSON")
    if canned:
        return canned

    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("ZTA_LLM_API_KEY")
    if not api_key:
        raise RuntimeError("No LLM API key (OPENAI_API_KEY or ZTA_LLM_API_KEY)")

    model = os.environ.get("ZTA_LLM_MODEL", "gpt-4o-mini")
    base = os.environ.get("ZTA_LLM_BASE_URL", "https://api.openai.com/v1")

    try:
        import urllib.request

        body = json.dumps(
            {
                "model": model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
        ).encode()
        req = urllib.request.Request(
            f"{base.rstrip('/')}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
            payload: dict[str, Any] = json.loads(resp.read().decode())
        return payload["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"LLM judge HTTP failed: {exc}") from exc
