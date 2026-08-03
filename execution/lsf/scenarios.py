"""Scenario helpers: choose bsub vs bsub+bwait based on workflow stage."""

from __future__ import annotations

from typing import Any, Sequence

from zta.execution.lsf.client import LsfClient, get_lsf_client
from zta.execution.lsf.models import (
    JobRecord,
    LsfSubmitRequest,
    LsfSubmitResult,
    WaitMode,
)

# Human-readable matrix for docs / operators
SCENARIO_MATRIX: dict[str, dict[str, str]] = {
    "sync_wait": {
        "when": "Single sim/opt step must finish before next Temporal step",
        "bsub": "yes",
        "bwait": "yes (ended(jobid))",
        "queue": "spectre",
    },
    "async_submit": {
        "when": "Fire job; Temporal continues; poll later",
        "bsub": "yes",
        "bwait": "no",
        "queue": "spectre_pvt",
    },
    "parallel_fanout": {
        "when": "PVT corners / monte-carlo N-way",
        "bsub": "yes × N (or job array)",
        "bwait": "yes (ended(j1) && ended(j2) && ...)",
        "queue": "spectre_pvt",
    },
    "dependency_chain": {
        "when": "Stage B after A (e.g. extract after sim)",
        "bsub": "yes with -w done(parent)",
        "bwait": "yes",
        "queue": "spectre",
    },
    "pex_sync": {
        "when": "Layout PEX/LVS must complete",
        "bsub": "yes",
        "bwait": "yes",
        "queue": "pex",
    },
    "interactive_sync": {
        "when": "Short migration / SKILL wrapper",
        "bsub": "yes",
        "bwait": "yes",
        "queue": "interactive",
    },
}


def run_scenario(
    scenario: str,
    command: str,
    *,
    client: LsfClient | None = None,
    design_id: str = "",
    workflow_id: str = "",
    work_dir: str = "",
    job_name: str = "",
    parent_job_id: str | None = None,
    env: dict[str, str] | None = None,
    extra_bsub_args: list[str] | None = None,
    commands: Sequence[str] | None = None,
) -> LsfSubmitResult:
    """Dispatch by scenario name.

    - parallel_fanout: pass ``commands`` (list) for N jobs
    - dependency_chain: pass ``parent_job_id``
    - others: single ``command``
    """
    client = client or get_lsf_client()

    if scenario == "parallel_fanout":
        cmds = list(commands or ([command] if command else []))
        if not cmds:
            raise ValueError("parallel_fanout requires commands or command")
        reqs = [
            LsfSubmitRequest(
                command=c,
                scenario="async_submit",
                design_id=design_id,
                workflow_id=workflow_id,
                work_dir=work_dir,
                job_name=f"{job_name}_{i}" if job_name else "",
                env=env or {},
                extra_bsub_args=extra_bsub_args or [],
            )
            for i, c in enumerate(cmds)
        ]
        return client.submit_many(reqs, scenario="parallel_fanout", wait=True)

    req = LsfSubmitRequest(
        command=command,
        scenario=scenario,
        design_id=design_id,
        workflow_id=workflow_id,
        work_dir=work_dir,
        job_name=job_name,
        parent_job_id=parent_job_id,
        env=env or {},
        extra_bsub_args=extra_bsub_args or [],
    )
    return client.submit(req)


def wait_for_job(
    job_id: str,
    *,
    client: LsfClient | None = None,
    max_wait_s: float = 14400,
) -> JobRecord:
    """Explicit bwait/poll for a previously async-submitted job."""
    client = client or get_lsf_client()
    return client.wait(job_id, mode=WaitMode.BWAIT, max_wait_s=max_wait_s)


def scenario_help() -> list[dict[str, Any]]:
    return [{"name": k, **v} for k, v in SCENARIO_MATRIX.items()]
