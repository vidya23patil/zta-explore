"""Temporal activities for orchestrator judge + routed execution."""

from __future__ import annotations

from typing import Any

from temporalio import activity

from zta.models import NetlistState
from zta.orchestration.judge import judge_resources
from zta.orchestration.models import JobKind, JobProfile, ResourceDecision
from zta.orchestration.router import execute_routed, run_spice_routed


@activity.defn
async def judge_resources_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Orchestrator: decide local vs LSF + cores + memory + physical queue.

    Pulls live ``bqueues`` snapshot (or stub) so LLM/heuristic can pick a
    real LSF queue name and avoid overloaded queues.
    """
    from zta.orchestration.lsf_snapshot import (
        ClusterSnapshot,
        get_cluster_snapshot,
    )

    profile = JobProfile.model_validate(payload.get("profile") or payload)
    override = payload.get("override")
    cluster = None
    if payload.get("cluster"):
        cluster = ClusterSnapshot.model_validate(payload["cluster"])
    elif payload.get("refresh_cluster", True):
        cluster = get_cluster_snapshot(
            force_refresh=bool(payload.get("force_refresh_cluster"))
        )

    decision = judge_resources(
        profile, override=override, cluster=cluster, refresh_cluster=False
    )
    activity.logger.info(
        "resource_judge by=%s placement=%s cores=%s mem_mb=%s "
        "logical_q=%s bsub_q=%s conf=%.2f | %s",
        decision.judged_by,
        decision.placement.value,
        decision.cores,
        decision.memory_mb,
        decision.queue_key,
        decision.bsub_queue or "-",
        decision.confidence,
        decision.rationale[:160],
    )
    out = decision.model_dump()
    if cluster is not None:
        out["_cluster"] = cluster.slim_for_llm(max_queues=12)
    return out


@activity.defn
async def lsf_cluster_snapshot_activity(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch structured bqueues snapshot for orchestrator / operators (0 tokens)."""
    from zta.orchestration.lsf_snapshot import get_cluster_snapshot

    payload = payload or {}
    snap = get_cluster_snapshot(force_refresh=bool(payload.get("force_refresh")))
    activity.logger.info(
        "bqueues_snapshot source=%s n_queues=%s hosts=%s",
        snap.source,
        len(snap.queues),
        snap.hosts_available,
    )
    return {
        "snapshot": snap.model_dump(),
        "slim": snap.slim_for_llm(),
    }


@activity.defn
async def run_spice_routed_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Judge (or accept decision) then run spice local or LSF."""
    state = NetlistState.model_validate(payload["netlist"])
    if payload.get("decision"):
        decision = ResourceDecision.model_validate(payload["decision"])
    else:
        profile = JobProfile.model_validate(
            payload.get("profile")
            or {
                "job_kind": JobKind.SPICE_AC.value,
                "design_id": payload.get("design_id") or "",
                "workflow_id": payload.get("workflow_id") or "",
                "device_count": payload.get("device_count"),
                "corner_count": payload.get("corner_count") or 1,
            }
        )
        decision = judge_resources(profile, override=payload.get("override"))

    metrics = run_spice_routed(
        state,
        decision,
        workflow_id=payload.get("workflow_id") or "",
        design_id=payload.get("design_id") or "",
        mode=payload.get("mode") or "ax",
    )
    activity.logger.info(
        "spice_routed placement=%s cores=%s PM=%s (exec 0 tokens; judge=%s)",
        metrics.get("_placement"),
        decision.cores,
        metrics.get("phase_margin"),
        decision.judged_by,
    )
    return metrics


@activity.defn
async def run_routed_command_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Generic command: local shell not used — LSF or caller-supplied local_result.

    For LSF: provide decision + command.
    For local: provide decision.placement=local and local_result already computed,
    or use a simple echo command via LSF only when placement=lsf.
    """
    decision = ResourceDecision.model_validate(payload["decision"])
    if decision.placement.value == "local":
        # Local generic: execute command via subprocess for parity
        import subprocess

        cmd = payload.get("command") or "true"

        def _local() -> dict[str, Any]:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                check=False,
            )
            return {
                "exit_code": proc.returncode,
                "stdout": (proc.stdout or "")[-4000:],
                "stderr": (proc.stderr or "")[-4000:],
            }

        return execute_routed(
            decision=decision,
            local_fn=_local,
            design_id=payload.get("design_id") or "",
            workflow_id=payload.get("workflow_id") or "",
        )

    return execute_routed(
        decision=decision,
        command=payload["command"],
        design_id=payload.get("design_id") or "",
        workflow_id=payload.get("workflow_id") or "",
        work_dir=payload.get("work_dir") or "",
        job_name=payload.get("job_name") or "",
        env=payload.get("env") or {},
    )
