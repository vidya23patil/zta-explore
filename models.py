"""Typed contracts for ZTA planes — schemas are code, not free-form LLM text."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class TechNode(BaseModel):
    name: str
    nm: float
    foundry: str = ""


class DesignConfig(BaseModel):
    """Input to AnalogDesignOptimizationWorkflow."""

    design_id: str
    topology: str = "two_stage_opamp"
    source_netlist_path: str = ""
    source_node: TechNode | None = None
    target_node: TechNode | None = None
    ported_from: str | None = None
    specs: dict[str, float] = Field(
        default_factory=lambda: {
            "phase_margin_min": 60.0,
            "gain_db_min": 40.0,
        }
    )
    max_iterations: int = 10
    pdk: str = ""


class ScalarMetrics(BaseModel):
    """Discrete post-processed metrics — never full waveforms."""

    phase_margin: float | None = None  # deg
    gain_db: float | None = None
    gain_margin: float | None = None  # dB
    ugb_hz: float | None = None
    power_mw: float | None = None
    corner: str = "TT_nominal"
    extra: dict[str, float] = Field(default_factory=dict)

    def meets_specs(self, specs: dict[str, float]) -> bool:
        if self.phase_margin is None or self.gain_db is None:
            return False
        pm_ok = self.phase_margin >= specs.get("phase_margin_min", 60.0)
        gain_ok = self.gain_db >= specs.get("gain_db_min", 40.0)
        return pm_ok and gain_ok


class NetlistState(BaseModel):
    """Opaque handle + sizing vector the optimizer mutates."""

    path: str = ""
    content: str = ""
    params: dict[str, float] = Field(default_factory=dict)
    pdk: str = ""
    revision: int = 0


class EdaErrorType(str, Enum):
    SINGULAR_MATRIX = "SINGULAR_MATRIX"
    TIMESTEP_TOO_SMALL = "TIMESTEP_TOO_SMALL"
    NONCONVERGENCE = "NONCONVERGENCE"
    MISSING_MODEL = "MISSING_MODEL"
    FLOATING_NODE = "FLOATING_NODE"
    LVS_FAIL = "LVS_FAIL"
    DRC_FAIL = "DRC_FAIL"
    UNKNOWN = "UNKNOWN"


class LogAnalysis(BaseModel):
    error_type: EdaErrorType = EdaErrorType.UNKNOWN
    summary: str = ""
    suggested_fix: str = ""
    floating_nets: list[str] = Field(default_factory=list)
    recoverable: bool = False
    raw_excerpt: str = ""


class KgRecord(BaseModel):
    node_id: str
    design_id: str
    status: str = "written"


class BenchmarkComparison(BaseModel):
    topology: str
    rank_by_phase_margin: int | None = None
    best_historical_pm: float | None = None
    peers: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowResult(BaseModel):
    status: str
    final_metrics: ScalarMetrics | None = None
    kg_node_id: str | None = None
    benchmark_comparison: BenchmarkComparison | None = None
    diagnostics: LogAnalysis | None = None
    iterations: int = 0
