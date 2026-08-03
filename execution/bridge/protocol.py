"""Abstract Cadence access for ZTA Execution Plane (0 tokens)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from zta.execution.bridge.results import SimulationResult, VirtuosoResult


class VirtuosoRunner(ABC):
    @abstractmethod
    def ensure_ready(self, timeout: int = 10) -> VirtuosoResult: ...

    @abstractmethod
    def execute_skill(self, skill_code: str, timeout: float = 30.0) -> VirtuosoResult: ...

    @abstractmethod
    def load_il(self, path: str | Path, timeout: float = 120.0) -> VirtuosoResult: ...


class SpectreRunner(ABC):
    @abstractmethod
    def run(
        self,
        netlist: str | Path,
        *,
        mode: str = "ax",
        timeout_s: float = 3600.0,
        params: dict[str, Any] | None = None,
        work_dir: str | Path | None = None,
    ) -> SimulationResult: ...

    def run_parallel(
        self,
        tasks: list[tuple[str | Path, dict[str, Any]]],
        *,
        mode: str = "ax",
        max_workers: int = 4,
    ) -> list[SimulationResult]:
        """Default sequential fallback; real backends may parallelize."""
        return [
            self.run(netlist, mode=mode, params=params or {})
            for netlist, params in tasks
        ]


class BridgeBackend(ABC):
    """Factory for Execution-plane Cadence drivers."""

    name: str = "abstract"

    @abstractmethod
    def virtuoso(self, profile: str | None = None) -> VirtuosoRunner: ...

    @abstractmethod
    def spectre(self, profile: str | None = None) -> SpectreRunner: ...
