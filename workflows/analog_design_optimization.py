"""Analog design optimization workflow under Zero Token Architecture.

Orchestrator (with optional LLM resource judge) decides local vs LSF and
cores/memory per run. Execution of Spectre/opt stays zero-token.
LLM for physics/sizing is still absent from the sim loop.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from zta.execution.activities import (
        apply_convergence_helper,
        bayesian_optimize_activity,
        migrate_netlist_activity,
        push_to_knowledge_graph_activity,
        query_kg_benchmarks_activity,
        run_spice_simulation_activity,
    )
    from zta.exception.activities import classify_eda_log_activity
    from zta.models import DesignConfig, EdaErrorType, ScalarMetrics
    from zta.orchestration.activities import judge_resources_activity


@workflow.defn
class AnalogDesignOptimizationWorkflow:
    """Migrate → judge resources → sim/opt loop → KG."""

    @workflow.run
    async def run(self, design_config: dict[str, Any]) -> dict[str, Any]:
        cfg = DesignConfig.model_validate(design_config)
        activity_opts: dict[str, Any] = {
            "start_to_close_timeout": timedelta(minutes=15),
            "retry_policy": RetryPolicy(maximum_attempts=1),
        }
        judge_opts: dict[str, Any] = {
            "start_to_close_timeout": timedelta(seconds=60),
            "retry_policy": RetryPolicy(maximum_attempts=2),
        }

        netlist = await workflow.execute_activity(
            migrate_netlist_activity,
            cfg.model_dump(mode="json"),
            **activity_opts,
        )

        # Orchestrator: one resource judgment for this design's spice class.
        # LLM judge (if enabled) sets placement + cores + memory — not W/L.
        resource_decision = await workflow.execute_activity(
            judge_resources_activity,
            {
                "profile": {
                    "job_kind": "spice_ac",
                    "design_id": cfg.design_id,
                    "workflow_id": cfg.design_id,
                    "topology": cfg.topology,
                    "analysis": "ac",
                    "device_count": design_config.get("device_count"),
                    "corner_count": design_config.get("corner_count") or 1,
                    "estimated_runtime_s": design_config.get("estimated_runtime_s"),
                    "prefer_local": design_config.get("prefer_local"),
                    "prefer_lsf": design_config.get("prefer_lsf"),
                    "notes": design_config.get("judge_notes") or "",
                },
                "override": design_config.get("resource_override"),
            },
            **judge_opts,
        )
        workflow.logger.info(
            "resource_decision placement=%s cores=%s mem=%s by=%s",
            resource_decision.get("placement"),
            resource_decision.get("cores"),
            resource_decision.get("memory_mb"),
            resource_decision.get("judged_by"),
        )

        optimized = False
        iteration = 0
        max_iterations = cfg.max_iterations
        metrics: dict[str, Any] = {}

        while not optimized and iteration < max_iterations:
            iteration += 1
            try:
                # Re-judge only when profile changes materially; default: reuse.
                # Per-run re-judge: set design_config["rejudge_each_iteration"]=True
                decision = resource_decision
                if design_config.get("rejudge_each_iteration"):
                    decision = await workflow.execute_activity(
                        judge_resources_activity,
                        {
                            "profile": {
                                "job_kind": "spice_ac",
                                "design_id": cfg.design_id,
                                "topology": cfg.topology,
                                "analysis": "ac",
                                "device_count": design_config.get("device_count"),
                                "notes": f"iteration={iteration}",
                            }
                        },
                        **judge_opts,
                    )

                sim_results = await workflow.execute_activity(
                    run_spice_simulation_activity,
                    {
                        "netlist": netlist,
                        "decision": decision,
                        "design_id": cfg.design_id,
                        "workflow_id": cfg.design_id,
                    },
                    **activity_opts,
                )
                # Strip orchestration metadata before ScalarMetrics validate
                scalar_payload = {
                    k: v for k, v in sim_results.items() if not k.startswith("_")
                }
                scalar = ScalarMetrics.model_validate(scalar_payload)

                if scalar.meets_specs(cfg.specs):
                    optimized = True
                    metrics = sim_results
                else:
                    netlist = await workflow.execute_activity(
                        bayesian_optimize_activity,
                        {
                            "netlist": netlist,
                            "results": scalar_payload,
                            "specs": cfg.specs,
                        },
                        **activity_opts,
                    )

            except ActivityError as err:
                workflow.logger.warn(
                    "Simulation failed at iteration %s. Invoking exception plane.",
                    iteration,
                )
                raw_log = str(err.cause) if err.cause else str(err)

                log_analysis = await workflow.execute_activity(
                    classify_eda_log_activity,
                    {"raw_log": raw_log, "stage": "SPICE_SIMULATION"},
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )

                error_type = log_analysis.get("error_type")
                if error_type in (EdaErrorType.SINGULAR_MATRIX.value, "SINGULAR_MATRIX"):
                    netlist = apply_convergence_helper(netlist)
                    continue

                return {
                    "status": "FAILED",
                    "diagnostics": log_analysis,
                    "iterations": iteration,
                    "resource_decision": resource_decision,
                }

        if not optimized:
            return {
                "status": "MAX_ITERATIONS",
                "final_metrics": metrics or None,
                "iterations": iteration,
                "resource_decision": resource_decision,
            }

        kg_record = await workflow.execute_activity(
            push_to_knowledge_graph_activity,
            {
                "design_id": cfg.design_id,
                "topology": cfg.topology,
                "pdk": cfg.pdk,
                "metrics": {k: v for k, v in metrics.items() if not k.startswith("_")},
            },
            **activity_opts,
        )

        comparison = await workflow.execute_activity(
            query_kg_benchmarks_activity,
            {
                "design_id": cfg.design_id,
                "topology": cfg.topology,
                "metrics": {k: v for k, v in metrics.items() if not k.startswith("_")},
            },
            **activity_opts,
        )

        return {
            "status": "SUCCESS",
            "final_metrics": metrics,
            "kg_node_id": kg_record.get("node_id"),
            "benchmark_comparison": comparison,
            "iterations": iteration,
            "resource_decision": resource_decision,
        }
