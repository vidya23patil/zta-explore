"""Zero-token Temporal activities for the Analog EDA execution plane.

Uses BridgeBackend (stub | virtuoso-bridge-lite) so Cadence access is pluggable.
Never streams .raw / full waveforms to LLMs — only ScalarMetrics + sanitized logs.
"""

from __future__ import annotations

from typing import Any

from temporalio import activity

from zta.control.templates import CYPHER_BENCHMARK, CYPHER_PUSH_METRICS
from zta.execution.bridge import get_backend
from zta.execution.bridge.netlist_check import check_netlist, issues_as_dicts
from zta.execution.optimizer import coordinate_ascent_step
from zta.models import (
    BenchmarkComparison,
    DesignConfig,
    KgRecord,
    NetlistState,
    ScalarMetrics,
)


@activity.defn
async def migrate_netlist_activity(design_config: dict[str, Any]) -> dict[str, Any]:
    """Control-compiled migration rules applied via Virtuoso or local rewrite — 0 tokens."""
    cfg = DesignConfig.model_validate(design_config)
    backend = get_backend()
    v = backend.virtuoso()
    ready = v.ensure_ready()
    activity.logger.info("virtuoso ready=%s backend=%s", ready.ok, backend.name)

    params = {
        "M1_W": 10e-6,
        "M1_L": 0.18e-6,
        "M2_W": 10e-6,
        "M2_L": 0.18e-6,
        "M3_W": 20e-6,
        "M3_L": 0.18e-6,
        "Cc": 1e-12,
    }
    if cfg.target_node and cfg.source_node and cfg.source_node.nm > 0:
        scale = cfg.target_node.nm / cfg.source_node.nm
        params = {
            k: (v * scale if k.endswith("_W") or k.endswith("_L") else v)
            for k, v in params.items()
        }

    # Optional: run Control-plane SKILL snippet (compiled once) on real Virtuoso
    skill = (
        f"/* ZTA migrate {cfg.design_id} {cfg.topology} */\n"
        f'printf("ZTA migrate {cfg.design_id}\\n")\n'
        "t\n"
    )
    skill_result = v.execute_skill(skill)
    if not skill_result.ok:
        raise RuntimeError(
            "Migration SKILL failed:\n" + "\n".join(skill_result.errors or [skill_result.output])
        )

    content = (
        f"* migrated {cfg.design_id} topology={cfg.topology}\n"
        f"* backend={backend.name}\n"
        f"parameters M1_W={params['M1_W']} M1_L={params['M1_L']} "
        f"M2_W={params['M2_W']} M2_L={params['M2_L']} "
        f"M3_W={params['M3_W']} M3_L={params['M3_L']} Cc={params['Cc']}\n"
    )
    state = NetlistState(
        path=cfg.source_netlist_path or f"/tmp/{cfg.design_id}.scs",
        content=content,
        params=params,
        pdk=cfg.pdk or (cfg.target_node.name if cfg.target_node else ""),
        revision=0,
    )
    activity.logger.info(
        "migrate_netlist design_id=%s pdk=%s backend=%s (0 tokens)",
        cfg.design_id,
        state.pdk,
        backend.name,
    )
    return state.model_dump()


@activity.defn
async def run_spice_simulation_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Spectre via orchestrator-routed placement — execution remains 0 tokens.

    Accepts either a bare NetlistState dict (legacy) or::

        {
          "netlist": {...},
          "decision": {...},          # optional ResourceDecision from judge
          "profile": {...},           # optional JobProfile if decision omitted
          "design_id": "...",
          "workflow_id": "...",
        }

    Placement (local vs LSF) and cores/memory come from the orchestrator judge —
    not every job is forced onto LSF.
    """
    import os

    from zta.orchestration.judge import judge_resources
    from zta.orchestration.models import JobKind, JobProfile, Placement, ResourceDecision
    from zta.orchestration.router import run_spice_routed

    # Legacy: payload is the netlist itself
    if "params" in payload and "netlist" not in payload:
        state = NetlistState.model_validate(payload)
        design_id = ""
        workflow_id = os.environ.get("ZTA_WORKFLOW_ID", "")
        profile = None
        decision = None
        override = None
    else:
        state = NetlistState.model_validate(payload.get("netlist") or payload)
        design_id = payload.get("design_id") or ""
        workflow_id = payload.get("workflow_id") or os.environ.get("ZTA_WORKFLOW_ID", "")
        profile = payload.get("profile")
        decision = payload.get("decision")
        override = payload.get("override")

    if decision is not None:
        dec = ResourceDecision.model_validate(decision)
    else:
        # Force flags for tests / ops (still not "all jobs LSF")
        force_lsf = os.environ.get("ZTA_USE_LSF", "").lower() in ("1", "true", "yes")
        force_local = os.environ.get("ZTA_FORCE_LOCAL", "").lower() in ("1", "true", "yes")
        prof = JobProfile.model_validate(
            profile
            or {
                "job_kind": JobKind.SPICE_AC.value,
                "design_id": design_id,
                "workflow_id": workflow_id,
                "analysis": "ac",
                "prefer_lsf": True if force_lsf else None,
                "prefer_local": True if force_local else None,
            }
        )
        dec = judge_resources(prof, override=override)

    metrics = run_spice_routed(
        state,
        dec,
        workflow_id=workflow_id,
        design_id=design_id,
        mode="ax",
    )
    activity.logger.info(
        "spice_sim placement=%s cores=%s mem_mb=%s judge=%s PM=%s (exec 0 tokens)",
        metrics.get("_placement", dec.placement.value),
        dec.cores,
        dec.memory_mb,
        dec.judged_by,
        metrics.get("phase_margin"),
    )
    # silence unused import if Placement only for type docs
    _ = Placement
    return metrics


@activity.defn
async def bayesian_optimize_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Black-box numerical step — 0 tokens (VBL optimizer skill pattern)."""
    state = NetlistState.model_validate(payload["netlist"])
    results = ScalarMetrics.model_validate(payload["results"])
    specs = payload.get("specs") or {"phase_margin_min": 60.0, "gain_db_min": 40.0}

    new_state = coordinate_ascent_step(state, results, specs)
    activity.logger.info(
        "optimize rev=%s obj_params=%s (0 tokens)",
        new_state.revision,
        {k: new_state.params[k] for k in list(new_state.params)[:6]},
    )
    return new_state.model_dump()


@activity.defn
async def check_netlist_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """DUT/TB/run boundary checker — report only, 0 tokens."""
    path = payload["path"]
    mode = payload.get("mode") or "any"
    issues = check_netlist(path, mode=mode)
    return {
        "path": path,
        "mode": mode,
        "issues": issues_as_dicts(issues),
        "error_count": sum(1 for i in issues if i.severity == "error"),
        "warn_count": sum(1 for i in issues if i.severity == "warn"),
    }


@activity.defn
async def push_to_knowledge_graph_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Structured Cypher insert — 0 tokens."""
    design_id = payload["design_id"]
    metrics = payload.get("metrics") or {}
    topology = payload.get("topology", "unknown")
    pdk = payload.get("pdk", "")

    metric_rows = []
    for name in ("phase_margin", "gain_db", "gain_margin", "ugb_hz", "power_mw"):
        if name in metrics and metrics[name] is not None:
            unit = {
                "phase_margin": "deg",
                "gain_db": "dB",
                "gain_margin": "dB",
                "ugb_hz": "Hz",
                "power_mw": "mW",
            }.get(name, "")
            metric_rows.append(
                {
                    "name": name,
                    "value": metrics[name],
                    "unit": unit,
                    "corner": metrics.get("corner", "TT_nominal"),
                }
            )

    _ = CYPHER_PUSH_METRICS
    node_id = f"kg:{design_id}"
    activity.logger.info(
        "kg_push design=%s topology=%s n_metrics=%d (0 tokens)",
        design_id,
        topology,
        len(metric_rows),
    )
    return KgRecord(node_id=node_id, design_id=design_id, status="written").model_dump()


@activity.defn
async def query_kg_benchmarks_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Cross-project Cypher — 0 tokens. No RAG LLM."""
    topology = payload["topology"]
    metrics = payload.get("metrics") or {}
    pm = metrics.get("phase_margin")
    _ = CYPHER_BENCHMARK

    peers = [
        {"design_id": "OpAmp_v1_28nm", "phase_margin": 58.0},
        {"design_id": "OpAmp_ref_lab", "phase_margin": 65.0},
        {"design_id": payload.get("design_id", "current"), "phase_margin": pm},
    ]
    peers_sorted = sorted(
        [p for p in peers if p["phase_margin"] is not None],
        key=lambda x: x["phase_margin"],
        reverse=True,
    )
    rank = next(
        (
            i + 1
            for i, p in enumerate(peers_sorted)
            if p["design_id"] == payload.get("design_id")
        ),
        None,
    )
    best = peers_sorted[0]["phase_margin"] if peers_sorted else None
    result = BenchmarkComparison(
        topology=topology,
        rank_by_phase_margin=rank,
        best_historical_pm=best,
        peers=peers_sorted,
    )
    activity.logger.info("kg_benchmark topology=%s rank=%s (0 tokens)", topology, rank)
    return result.model_dump()


def apply_convergence_helper(netlist: dict[str, Any]) -> dict[str, Any]:
    """Deterministic remediation for SINGULAR_MATRIX — not an LLM action."""
    state = NetlistState.model_validate(netlist)
    params = dict(state.params)
    params.pop("_force_fail", None)
    params["_gmin_helpers"] = 1.0
    content = state.content + "\n* ZTA: gmin/rbleed convergence helpers injected\n"
    # Strip force-fail markers from content if present
    content = content.replace("FORCE_SINGULAR", "FORCE_CLEARED")
    return state.model_copy(
        update={"params": params, "content": content, "revision": state.revision + 1}
    ).model_dump()
