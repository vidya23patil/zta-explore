"""Orchestration contracts: job profiles and resource decisions."""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Placement(str, Enum):
    """Where the orchestrator places the job."""

    LOCAL = "local"  # in-process / same host as Temporal worker — no LSF
    LSF = "lsf"  # bsub to a defined queue


class JobKind(str, Enum):
    MIGRATE = "migrate"
    SPICE_DC = "spice_dc"
    SPICE_AC = "spice_ac"
    SPICE_TRAN = "spice_tran"
    SPICE_PSS = "spice_pss"
    SPICE_NOISE = "spice_noise"
    SPICE_PVT_CORNER = "spice_pvt_corner"
    OPT_STEP = "opt_step"
    PEX = "pex"
    LVS = "lvs"
    DRC = "drc"
    KG_PUSH = "kg_push"
    GENERIC = "generic"


class JobProfile(BaseModel):
    """Facts the judge uses — scalars only, never netlists/waveforms."""

    job_kind: JobKind = JobKind.GENERIC
    design_id: str = ""
    workflow_id: str = ""
    topology: str = ""
    analysis: str = ""  # ac|tran|dc|pss|...
    # Complexity hints (orchestrator / control fills these)
    device_count: int | None = None
    hierarchy_depth: int | None = None
    corner_count: int = 1
    sweep_points: int = 1
    estimated_runtime_s: float | None = None
    has_veriloga: bool = False
    has_pex_parasitics: bool = False
    tran_noise: bool = False
    # Soft preferences from user/config (judge may override)
    prefer_local: bool | None = None
    prefer_lsf: bool | None = None
    # Hard caps from site policy
    max_cores: int = 32
    max_memory_mb: int = 262144
    min_cores: int = 1
    min_memory_mb: int = 1024
    # Extra context for LLM judge (short strings only)
    notes: str = ""
    tags: dict[str, str] = Field(default_factory=dict)

    def signature(self) -> str:
        """Cache key for resource decisions (avoid re-judging identical profiles)."""
        payload = self.model_dump(mode="json")
        # exclude volatile ids from signature so similar jobs share cache
        payload.pop("workflow_id", None)
        raw = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:24]


class ResourceDecision(BaseModel):
    """Orchestrator output: placement + LSF resources (if any)."""

    placement: Placement = Placement.LOCAL
    cores: int = 1
    memory_mb: int = 4096
    # LSF-only fields (ignored when local)
    queue_key: str = "spectre"  # ZTA logical key (spectre, pex, …)
    bsub_queue: str = ""  # physical LSF queue name for bsub -q (from live bqueues)
    scenario: str = "sync_wait"  # bsub/bwait policy when placement=lsf
    runtime_limit_min: int | None = None
    res_req: str = ""  # optional extra -R
    # Provenance
    judged_by: str = "heuristic"  # heuristic | llm | override | cache
    rationale: str = ""
    confidence: float = 1.0
    # Optional: force wait mode
    wait_mode: str | None = None  # none|bwait|...
    profile_signature: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)

    def clamp(self, profile: JobProfile) -> "ResourceDecision":
        self.cores = int(min(max(self.cores, profile.min_cores), profile.max_cores))
        self.memory_mb = int(
            min(max(self.memory_mb, profile.min_memory_mb), profile.max_memory_mb)
        )
        if self.placement == Placement.LOCAL:
            # local runs don't need big LSF allocations
            self.cores = min(self.cores, profile.max_cores)
        return self

    def bsub_resource_args(self) -> list[str]:
        """Extra bsub flags from this decision."""
        args: list[str] = ["-n", str(self.cores)]
        # memory via rusage (common LSF pattern)
        mem_r = f"rusage[mem={self.memory_mb}]"
        if self.res_req:
            # merge simply: pass both -R if needed
            args.extend(["-R", self.res_req])
            if "rusage[mem=" not in self.res_req:
                args.extend(["-R", mem_r])
        else:
            args.extend(["-R", f"span[hosts=1] {mem_r}"])
        if self.runtime_limit_min:
            args.extend(["-W", str(int(self.runtime_limit_min))])
        return args
