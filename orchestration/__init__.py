"""Orchestrator: placement (local vs LSF) + resource judgment (cores/memory).

The orchestrator decides *where* and *with what resources* a job runs.
The Execution plane still runs the tool with 0 tokens once placement is fixed.
"""

from zta.orchestration.models import (
    JobKind,
    JobProfile,
    Placement,
    ResourceDecision,
)
from zta.orchestration.judge import get_resource_judge, judge_resources
from zta.orchestration.lsf_snapshot import ClusterSnapshot, get_cluster_snapshot
from zta.orchestration.router import execute_routed

__all__ = [
    "JobKind",
    "JobProfile",
    "Placement",
    "ResourceDecision",
    "ClusterSnapshot",
    "get_resource_judge",
    "judge_resources",
    "get_cluster_snapshot",
    "execute_routed",
]
