"""Temporal activities for LSF submit / wait / track (0 tokens)."""

from __future__ import annotations

from typing import Any

from temporalio import activity

from zta.execution.lsf.client import get_lsf_client
from zta.execution.lsf.models import LsfSubmitRequest, WaitMode
from zta.execution.lsf.scenarios import run_scenario, scenario_help
from zta.execution.lsf.tracker import read_log_tail


@activity.defn
async def lsf_submit_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """bsub via scenario policy. wait_mode from scenario or payload override."""
    client = get_lsf_client()
    wait_mode = payload.get("wait_mode")
    req = LsfSubmitRequest(
        command=payload["command"],
        scenario=payload.get("scenario") or "sync_wait",
        queue_key=payload.get("queue_key"),
        job_name=payload.get("job_name") or "",
        work_dir=payload.get("work_dir") or "",
        workflow_id=payload.get("workflow_id") or "",
        design_id=payload.get("design_id") or "",
        parent_job_id=payload.get("parent_job_id"),
        env=payload.get("env") or {},
        extra_bsub_args=payload.get("extra_bsub_args") or [],
        array_spec=payload.get("array_spec"),
        wait_mode=WaitMode(wait_mode) if wait_mode else None,
        max_wait_s=payload.get("max_wait_s"),
    )
    result = client.submit(req)
    activity.logger.info(
        "lsf_submit job_id=%s queue=%s scenario=%s waited=%s ok=%s (0 tokens)",
        result.record.job_id,
        result.record.queue,
        result.record.scenario,
        result.waited,
        result.ok,
    )
    return {
        "ok": result.ok,
        "waited": result.waited,
        "wait_mode": result.wait_mode.value,
        "record": result.record.model_dump(),
        "children": [c.model_dump() for c in result.children],
    }


@activity.defn
async def lsf_wait_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """bwait / poll for one or many job ids (async_submit follow-up)."""
    client = get_lsf_client()
    job_ids = payload.get("job_ids") or []
    if payload.get("job_id"):
        job_ids = [payload["job_id"], *job_ids]
    max_wait_s = float(payload.get("max_wait_s") or 14400)
    poll_s = float(payload.get("poll_s") or 30)

    if len(job_ids) == 1:
        rec = client.wait(
            job_ids[0],
            mode=WaitMode.BWAIT,
            max_wait_s=max_wait_s,
            poll_s=poll_s,
        )
        records = [rec]
    else:
        records = client.wait_all(job_ids, max_wait_s=max_wait_s, poll_s=poll_s)

    activity.logger.info(
        "lsf_wait n=%s all_ok=%s (0 tokens)",
        len(records),
        all(r.ok for r in records),
    )
    return {
        "ok": all(r.ok for r in records),
        "records": [r.model_dump() for r in records],
    }


@activity.defn
async def lsf_status_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """bjobs snapshot + tracker latest."""
    client = get_lsf_client()
    job_id = payload["job_id"]
    rec = client.status(job_id)
    return rec.model_dump()


@activity.defn
async def lsf_fanout_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """parallel_fanout: bsub × N then bwait all (PVT corners)."""
    commands = payload.get("commands") or []
    if not commands:
        raise ValueError("lsf_fanout_activity requires commands: list[str]")
    result = run_scenario(
        "parallel_fanout",
        command="",
        commands=commands,
        design_id=payload.get("design_id") or "",
        workflow_id=payload.get("workflow_id") or "",
        work_dir=payload.get("work_dir") or "",
        job_name=payload.get("job_name") or "pvt",
        env=payload.get("env") or {},
    )
    activity.logger.info(
        "lsf_fanout n=%s ok=%s (0 tokens)",
        len(result.children),
        result.ok,
    )
    return {
        "ok": result.ok,
        "waited": result.waited,
        "wait_mode": result.wait_mode.value,
        "records": [c.model_dump() for c in result.children],
        "failed_job_ids": [c.job_id for c in result.children if not c.ok],
        "log_paths": [p for c in result.children for p in c.log_paths],
    }


@activity.defn
async def lsf_collect_logs_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Gather stdout/stderr tails for Exception plane (truncated)."""
    client = get_lsf_client()
    job_id = payload["job_id"]
    max_bytes = int(payload.get("max_bytes") or 4000)
    rec = client.tracker.latest_by_job_id(job_id) or client.status(job_id)
    tails = {
        "stdout": read_log_tail(rec.stdout_path, max_bytes) if rec.stdout_path else "",
        "stderr": read_log_tail(rec.stderr_path, max_bytes) if rec.stderr_path else "",
        "secondary": {
            p: read_log_tail(p, max_bytes) for p in (rec.secondary_logs or [])[:10]
        },
    }
    return {
        "job_id": job_id,
        "record": rec.model_dump(),
        "tails": tails,
        "log_paths": rec.log_paths,
    }


@activity.defn
async def lsf_scenario_matrix_activity(_payload: dict[str, Any] | None = None) -> list:
    """Return scenario → bsub/bwait matrix (for operators / control plane)."""
    return scenario_help()
