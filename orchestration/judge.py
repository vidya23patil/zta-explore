"""Resource judge: heuristic (0 tokens) or LLM (orchestrator-gated).

ZTA note
--------
* Placement + cores/memory are **orchestration** decisions, not sim hot-path
  physics. The transistor sizing loop stays deterministic.
* LLM is a **judge**, not an executor: it returns structured ResourceDecision
  JSON only. Actual Spectre/LSF work remains Execution plane (0 tokens).
* Prefer cache + heuristic fallback so tokens are not spent on every tiny job.
"""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod
from typing import Any

from zta.orchestration.lsf_snapshot import (
    ClusterSnapshot,
    apply_snapshot_to_decision,
    get_cluster_snapshot,
)
from zta.orchestration.models import JobKind, JobProfile, Placement, ResourceDecision

# In-process cache: signature → decision (placement/cores/mem; queue refreshed live)
_CACHE: dict[str, ResourceDecision] = {}
_CACHE_LOCK = threading.Lock()


class ResourceJudge(ABC):
    name: str = "abstract"

    @abstractmethod
    def judge(
        self,
        profile: JobProfile,
        *,
        cluster: ClusterSnapshot | None = None,
    ) -> ResourceDecision: ...


class HeuristicResourceJudge(ResourceJudge):
    """Deterministic policy — always available, 0 tokens."""

    name = "heuristic"

    # job_kind → (prefer_lsf, base_cores, base_mem_mb, queue_key, scenario)
    _TABLE: dict[JobKind, tuple[bool, int, int, str, str]] = {
        JobKind.MIGRATE: (False, 1, 4096, "interactive", "interactive_sync"),
        JobKind.SPICE_DC: (False, 1, 4096, "spectre", "sync_wait"),
        JobKind.SPICE_AC: (False, 2, 8192, "spectre", "sync_wait"),
        JobKind.SPICE_TRAN: (True, 4, 16384, "spectre", "sync_wait"),
        JobKind.SPICE_PSS: (True, 8, 32768, "spectre", "sync_wait"),
        JobKind.SPICE_NOISE: (True, 4, 16384, "spectre", "sync_wait"),
        JobKind.SPICE_PVT_CORNER: (True, 2, 8192, "spectre_pvt", "async_submit"),
        JobKind.OPT_STEP: (False, 2, 8192, "spectre", "sync_wait"),
        JobKind.PEX: (True, 8, 65536, "pex", "pex_sync"),
        JobKind.LVS: (True, 4, 32768, "pex", "pex_sync"),
        JobKind.DRC: (True, 8, 65536, "pex", "pex_sync"),
        JobKind.KG_PUSH: (False, 1, 1024, "interactive", "interactive_sync"),
        JobKind.GENERIC: (False, 2, 8192, "spectre", "sync_wait"),
    }

    def judge(
        self,
        profile: JobProfile,
        *,
        cluster: ClusterSnapshot | None = None,
    ) -> ResourceDecision:
        prefer_lsf, cores, mem, queue, scenario = self._TABLE.get(
            profile.job_kind, self._TABLE[JobKind.GENERIC]
        )

        # Scale by complexity hints
        devices = profile.device_count or 0
        if devices > 50_000:
            cores = min(profile.max_cores, cores * 4)
            mem = min(profile.max_memory_mb, mem * 4)
            prefer_lsf = True
        elif devices > 5_000:
            cores = min(profile.max_cores, cores * 2)
            mem = min(profile.max_memory_mb, mem * 2)
            prefer_lsf = True
        elif devices > 0 and devices < 200 and profile.job_kind in (
            JobKind.SPICE_DC,
            JobKind.SPICE_AC,
            JobKind.OPT_STEP,
        ):
            prefer_lsf = False  # tiny decks: local is fine

        if profile.corner_count > 1 or profile.sweep_points > 16:
            prefer_lsf = True
            queue = "spectre_pvt"
            scenario = "parallel_fanout" if profile.corner_count > 1 else scenario
            cores = max(cores, 2)

        if profile.tran_noise or profile.has_pex_parasitics:
            prefer_lsf = True
            mem = min(profile.max_memory_mb, int(mem * 1.5))
            cores = min(profile.max_cores, max(cores, 4))

        if profile.has_veriloga and profile.job_kind in (
            JobKind.SPICE_TRAN,
            JobKind.SPICE_PSS,
        ):
            mem = min(profile.max_memory_mb, int(mem * 1.25))

        if profile.prefer_local is True:
            prefer_lsf = False
        if profile.prefer_lsf is True:
            prefer_lsf = True

        # Estimated runtime: long jobs → LSF
        if profile.estimated_runtime_s and profile.estimated_runtime_s > 300:
            prefer_lsf = True

        placement = Placement.LSF if prefer_lsf else Placement.LOCAL
        runtime = None
        if placement == Placement.LSF:
            if profile.estimated_runtime_s:
                runtime = max(30, int(profile.estimated_runtime_s / 60) + 30)
            else:
                runtime = 240 if profile.job_kind != JobKind.PEX else 720

        rationale = (
            f"heuristic kind={profile.job_kind.value} devices={devices} "
            f"corners={profile.corner_count} → {placement.value} "
            f"cores={cores} mem_mb={mem} queue={queue}"
        )
        decision = ResourceDecision(
            placement=placement,
            cores=cores,
            memory_mb=mem,
            queue_key=queue,
            scenario=scenario,
            runtime_limit_min=runtime,
            judged_by=self.name,
            rationale=rationale,
            confidence=0.7,
            profile_signature=profile.signature(),
        ).clamp(profile)
        if cluster is not None:
            apply_snapshot_to_decision(decision, cluster, logical_key=queue)
        return decision


class LlmResourceJudge(ResourceJudge):
    """LLM judges placement + cores + memory; structured JSON only.

    Enabled when ZTA_RESOURCE_JUDGE=llm and ZTA_ENABLE_LLM=1.
    Falls back to heuristic on any failure.
    """

    name = "llm"

    def __init__(self, fallback: ResourceJudge | None = None) -> None:
        self.fallback = fallback or HeuristicResourceJudge()

    def judge(
        self,
        profile: JobProfile,
        *,
        cluster: ClusterSnapshot | None = None,
    ) -> ResourceDecision:
        if os.environ.get("ZTA_ENABLE_LLM", "").lower() not in ("1", "true", "yes"):
            d = self.fallback.judge(profile, cluster=cluster)
            d.judged_by = "heuristic"
            d.rationale = "LLM disabled; " + d.rationale
            return d

        try:
            from zta.orchestration.llm_client import judge_resources_with_llm

            decision = judge_resources_with_llm(profile, cluster=cluster)
            decision.judged_by = "llm"
            decision.profile_signature = profile.signature()
            decision = decision.clamp(profile)
            # Always reconcile physical queue with live snapshot after LLM pick
            if cluster is not None:
                apply_snapshot_to_decision(
                    decision, cluster, logical_key=decision.queue_key
                )
            return decision
        except Exception as exc:  # noqa: BLE001
            d = self.fallback.judge(profile, cluster=cluster)
            d.judged_by = "heuristic"
            d.rationale = f"LLM judge failed ({exc}); " + d.rationale
            d.extra = {**d.extra, "llm_error": str(exc)}
            return d


class CachedResourceJudge(ResourceJudge):
    """Wrap another judge with signature cache (cuts repeat LLM tokens)."""

    def __init__(self, inner: ResourceJudge) -> None:
        self.inner = inner
        self.name = f"cache+{inner.name}"

    def judge(
        self,
        profile: JobProfile,
        *,
        cluster: ClusterSnapshot | None = None,
    ) -> ResourceDecision:
        if os.environ.get("ZTA_RESOURCE_JUDGE_CACHE", "1").lower() in (
            "0",
            "false",
            "no",
        ):
            return self.inner.judge(profile, cluster=cluster)
        sig = profile.signature()
        with _CACHE_LOCK:
            if sig in _CACHE:
                cached = _CACHE[sig].model_copy(deep=True)
                cached.judged_by = f"cache/{cached.judged_by}"
                cached.rationale = f"cache hit {sig}: " + cached.rationale
                cached.profile_signature = sig
                # Refresh physical queue from *live* snapshot (volatile load)
                if cluster is not None and cached.placement == Placement.LSF:
                    apply_snapshot_to_decision(
                        cached, cluster, logical_key=cached.queue_key
                    )
                return cached
        decision = self.inner.judge(profile, cluster=cluster)
        with _CACHE_LOCK:
            # cache without binding to a single moment's pend counts
            to_store = decision.model_copy(deep=True)
            _CACHE[sig] = to_store
        return decision


def clear_judge_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def get_resource_judge() -> ResourceJudge:
    """
    ZTA_RESOURCE_JUDGE:
      heuristic  — always 0 tokens (default)
      llm        — LLM judge with heuristic fallback
      auto       — llm if ZTA_ENABLE_LLM else heuristic
    """
    mode = (os.environ.get("ZTA_RESOURCE_JUDGE") or "heuristic").strip().lower()
    if mode == "auto":
        mode = (
            "llm"
            if os.environ.get("ZTA_ENABLE_LLM", "").lower() in ("1", "true", "yes")
            else "heuristic"
        )
    if mode == "llm":
        return CachedResourceJudge(LlmResourceJudge())
    return CachedResourceJudge(HeuristicResourceJudge())


def judge_resources(
    profile: JobProfile | dict[str, Any],
    *,
    override: ResourceDecision | dict[str, Any] | None = None,
    cluster: ClusterSnapshot | None = None,
    refresh_cluster: bool = True,
) -> ResourceDecision:
    """Public entry: optional hard override from orchestrator/human.

    When ``refresh_cluster`` is true (default), pulls a live/stub ``bqueues``
    snapshot so the judge can pick physical queue names and avoid hot queues.
    """
    if not isinstance(profile, JobProfile):
        profile = JobProfile.model_validate(profile)

    snap = cluster
    if snap is None and refresh_cluster:
        if os.environ.get("ZTA_BQUEUES_ENABLE", "1").lower() not in (
            "0",
            "false",
            "no",
        ):
            snap = get_cluster_snapshot()

    if override is not None:
        if not isinstance(override, ResourceDecision):
            decision = ResourceDecision.model_validate(override)
        else:
            decision = override
        decision.judged_by = "override"
        decision.profile_signature = profile.signature()
        decision = decision.clamp(profile)
        if snap is not None:
            apply_snapshot_to_decision(
                decision, snap, logical_key=decision.queue_key
            )
        return decision

    return get_resource_judge().judge(profile, cluster=snap)


