"""Temporal worker for ZTA Analog EDA activities + workflows."""

from __future__ import annotations

import asyncio
import os

from temporalio.client import Client
from temporalio.worker import Worker

from zta.execution.activities import (
    bayesian_optimize_activity,
    check_netlist_activity,
    migrate_netlist_activity,
    push_to_knowledge_graph_activity,
    query_kg_benchmarks_activity,
    run_spice_simulation_activity,
)
from zta.execution.lsf.activities import (
    lsf_collect_logs_activity,
    lsf_fanout_activity,
    lsf_scenario_matrix_activity,
    lsf_status_activity,
    lsf_submit_activity,
    lsf_wait_activity,
)
from zta.exception.activities import classify_eda_log_activity
from zta.orchestration.activities import (
    judge_resources_activity,
    lsf_cluster_snapshot_activity,
    run_routed_command_activity,
    run_spice_routed_activity,
)
from zta.workflows.analog_design_optimization import AnalogDesignOptimizationWorkflow


async def run_worker() -> None:
    target = os.environ.get("TEMPORAL_HOST", "localhost:7233")
    namespace = os.environ.get("TEMPORAL_NAMESPACE", "default")
    task_queue = os.environ.get("ZTA_TASK_QUEUE", "zta-analog-eda")

    client = await Client.connect(target, namespace=namespace)
    worker = Worker(
        client,
        task_queue=task_queue,
        workflows=[AnalogDesignOptimizationWorkflow],
        activities=[
            migrate_netlist_activity,
            run_spice_simulation_activity,
            bayesian_optimize_activity,
            check_netlist_activity,
            push_to_knowledge_graph_activity,
            query_kg_benchmarks_activity,
            classify_eda_log_activity,
            # Orchestrator (placement + resource judge)
            judge_resources_activity,
            lsf_cluster_snapshot_activity,
            run_spice_routed_activity,
            run_routed_command_activity,
            # LSF Execution plane (only when placement=lsf)
            lsf_submit_activity,
            lsf_wait_activity,
            lsf_status_activity,
            lsf_fanout_activity,
            lsf_collect_logs_activity,
            lsf_scenario_matrix_activity,
        ],
    )
    print(f"ZTA worker listening on queue={task_queue} @ {target}")
    await worker.run()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
