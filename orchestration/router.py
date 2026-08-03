"""Execute a job according to ResourceDecision: local or LSF."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable

from zta.execution.bridge import get_backend
from zta.execution.bridge.metric_extract import extract_scalars
from zta.execution.lsf.client import get_lsf_client
from zta.execution.lsf.models import LsfSubmitRequest, WaitMode
from zta.execution.lsf.tracker import read_log_tail
from zta.models import NetlistState, ScalarMetrics
from zta.orchestration.models import Placement, ResourceDecision


def execute_routed(
    *,
    decision: ResourceDecision,
    command: str | None = None,
    local_fn: Callable[[], dict[str, Any]] | None = None,
    design_id: str = "",
    workflow_id: str = "",
    work_dir: str = "",
    job_name: str = "",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run either local_fn or LSF(command) based on decision.placement.

    Returns a dict with ``ok``, ``placement``, ``decision``, and either
    ``result`` (local) or ``lsf`` job record (+ optional metrics path).
    """
    if decision.placement == Placement.LOCAL:
        if local_fn is None:
            raise ValueError("placement=local requires local_fn")
        result = local_fn()
        return {
            "ok": True,
            "placement": Placement.LOCAL.value,
            "decision": decision.model_dump(),
            "result": result,
            "lsf": None,
        }

    # --- LSF path ---
    if not command:
        raise ValueError("placement=lsf requires command")
    client = get_lsf_client()
    wait_mode = None
    if decision.wait_mode:
        wait_mode = WaitMode(decision.wait_mode)
    req = LsfSubmitRequest(
        command=command,
        scenario=decision.scenario,
        queue_key=decision.queue_key,
        bsub_queue=decision.bsub_queue or None,
        job_name=job_name,
        work_dir=work_dir,
        workflow_id=workflow_id,
        design_id=design_id,
        env=env or {},
        extra_bsub_args=decision.bsub_resource_args(),
        wait_mode=wait_mode,
        max_wait_s=None
        if not decision.runtime_limit_min
        else int(decision.runtime_limit_min) * 60 + 600,
    )
    submit = client.submit(req)
    out: dict[str, Any] = {
        "ok": submit.ok,
        "placement": Placement.LSF.value,
        "decision": decision.model_dump(),
        "result": None,
        "lsf": {
            "record": submit.record.model_dump(),
            "waited": submit.waited,
            "children": [c.model_dump() for c in submit.children],
        },
    }
    if not submit.ok:
        tail = read_log_tail(submit.record.stderr_path or submit.record.stdout_path)
        out["error"] = (
            f"LSF job {submit.record.job_id} failed "
            f"(exit={submit.record.exit_code})\n{tail}"
        )
    return out


def run_spice_routed(
    state: NetlistState,
    decision: ResourceDecision,
    *,
    workflow_id: str = "",
    design_id: str = "",
    mode: str = "ax",
) -> dict[str, Any]:
    """Spice/Spectre with orchestrator placement + resource decision."""
    params = dict(state.params)
    if params.get("_force_fail") == 1.0:
        raise RuntimeError(
            "Fatal error: Singular matrix found when trying to solve DC operating point.\n"
            "Possible floating node: Net_04\n"
        )

    def _local() -> dict[str, Any]:
        backend = get_backend()
        sim = backend.spectre()
        netlist_arg = state.content if state.content.strip() else state.path
        result = sim.run(netlist_arg, mode=mode, params=params, timeout_s=3600.0)
        if not result.ok:
            raise RuntimeError(
                "\n".join(result.errors) if result.errors else "Spectre failed"
            )
        metrics = extract_scalars(
            result.data, corner=str(result.metadata.get("corner", "TT_nominal"))
        )
        payload = metrics.model_dump()
        payload["_placement"] = Placement.LOCAL.value
        payload["_decision"] = decision.model_dump()
        return payload

    if decision.placement == Placement.LOCAL:
        return _local()

    # LSF: write netlist + params, bsub runner with -n / mem from decision
    design = design_id or (Path(state.path).stem if state.path else "design")
    work = Path(state.path).parent if state.path else Path("/tmp")
    work = work / f"lsf_sim_r{state.revision}"
    work.mkdir(parents=True, exist_ok=True)
    netlist_path = work / "input.scs"
    if state.content.strip():
        netlist_path.write_text(state.content, encoding="utf-8")
    elif state.path and Path(state.path).exists():
        netlist_path.write_text(
            Path(state.path).read_text(encoding="utf-8"), encoding="utf-8"
        )
    else:
        netlist_path.write_text(state.content or "* empty\n", encoding="utf-8")
    params_path = work / "params.json"
    params_path.write_text(json.dumps(params), encoding="utf-8")
    metrics_path = work / "metrics.json"
    py = sys.executable
    cmd = (
        f"{py} -m zta.execution.lsf spectre "
        f"--netlist {netlist_path} --out {metrics_path} "
        f"--params-json {params_path} --mode {mode}"
    )
    routed = execute_routed(
        decision=decision,
        command=cmd,
        design_id=design,
        workflow_id=workflow_id,
        work_dir=str(work),
        job_name=f"spectre_{design}_r{state.revision}",
    )
    if not routed["ok"]:
        raise RuntimeError(routed.get("error") or "LSF spice failed")
    if not metrics_path.exists():
        raise RuntimeError(f"metrics missing after LSF job: {metrics_path}")
    payload = json.loads(metrics_path.read_text(encoding="utf-8"))
    if not payload.get("ok", True):
        raise RuntimeError(
            "Spectre on LSF reported failure:\n"
            + "\n".join(payload.get("errors") or ["unknown"])
        )
    metrics = payload.get("metrics") or {}
    metrics["_placement"] = Placement.LSF.value
    metrics["_decision"] = decision.model_dump()
    metrics["_lsf"] = {
        "job_id": routed["lsf"]["record"]["job_id"],
        "queue": routed["lsf"]["record"]["queue"],
        "stdout_path": routed["lsf"]["record"]["stdout_path"],
        "stderr_path": routed["lsf"]["record"]["stderr_path"],
        "work_dir": routed["lsf"]["record"]["work_dir"],
        "cores": decision.cores,
        "memory_mb": decision.memory_mb,
    }
    return metrics
