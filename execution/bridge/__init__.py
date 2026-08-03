"""Execution-plane bridge to Cadence (virtuoso-bridge-lite patterns).

No hard dependency on virtuoso_bridge — select backend via ZTA_BRIDGE_BACKEND.
"""

from zta.execution.bridge.protocol import BridgeBackend, SpectreRunner, VirtuosoRunner
from zta.execution.bridge.results import ExecutionStatus, SimulationResult, VirtuosoResult
from zta.execution.bridge.factory import get_backend

__all__ = [
    "BridgeBackend",
    "SpectreRunner",
    "VirtuosoRunner",
    "ExecutionStatus",
    "SimulationResult",
    "VirtuosoResult",
    "get_backend",
]
