"""Optional backend wrapping virtuoso-bridge-lite (Arcadia-1).

Install separately:
  pip install -e /path/to/virtuoso-bridge-lite
  # or when published: pip install virtuoso-bridge

Env (from upstream AGENTS.md):
  VB_REMOTE_HOST, VB_REMOTE_USER, VB_CADENCE_CSHRC, multi-profile suffixes
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

from zta.execution.bridge.protocol import BridgeBackend, SpectreRunner, VirtuosoRunner
from zta.execution.bridge.results import ExecutionStatus, SimulationResult, VirtuosoResult


def _map_status(raw: Any) -> ExecutionStatus:
    if raw is None:
        return ExecutionStatus.ERROR
    name = getattr(raw, "value", str(raw)).lower()
    for s in ExecutionStatus:
        if s.value == name:
            return s
    return ExecutionStatus.ERROR


def _bake_params(text: str, params: dict[str, Any]) -> str:
    """Spectre 21.1: CLI -param is broken — bake into netlist (VBL lesson)."""
    out = text
    for key, val in params.items():
        if key.startswith("_"):
            continue
        token = f"@@{key}@@"
        if token in out:
            out = out.replace(token, f"{val:.6g}" if isinstance(val, float) else str(val))
            continue
        # parameters KEY=old → parameters KEY=new (first occurrence)
        out = re.sub(
            rf"(parameters\s+[^\n]*\b{re.escape(key)}\s*=\s*)(\S+)",
            rf"\g<1>{val}",
            out,
            count=1,
        )
    return out


class VBLVirtuoso(VirtuosoRunner):
    def __init__(self, profile: str | None = None) -> None:
        from virtuoso_bridge import VirtuosoClient  # type: ignore

        if profile:
            self._client = VirtuosoClient.from_env(profile=profile)
        else:
            self._client = VirtuosoClient.from_env()

    def ensure_ready(self, timeout: int = 10) -> VirtuosoResult:
        r = self._client.ensure_ready(timeout=timeout)
        return VirtuosoResult(
            status=_map_status(r.status),
            output=getattr(r, "output", "") or "",
            errors=list(getattr(r, "errors", []) or []),
            warnings=list(getattr(r, "warnings", []) or []),
            execution_time=getattr(r, "execution_time", None),
            metadata=dict(getattr(r, "metadata", {}) or {}),
        )

    def execute_skill(self, skill_code: str, timeout: float = 30.0) -> VirtuosoResult:
        r = self._client.execute_skill(skill_code, timeout=timeout)
        return VirtuosoResult(
            status=_map_status(r.status),
            output=getattr(r, "output", "") or "",
            errors=list(getattr(r, "errors", []) or []),
            warnings=list(getattr(r, "warnings", []) or []),
            execution_time=getattr(r, "execution_time", None),
            metadata=dict(getattr(r, "metadata", {}) or {}),
        )

    def load_il(self, path: str | Path, timeout: float = 120.0) -> VirtuosoResult:
        p = Path(path)
        if hasattr(self._client, "load_il"):
            r = self._client.load_il(str(p), timeout=timeout)
        else:
            r = self._client.execute_skill(f'load("{p.as_posix()}")', timeout=timeout)
        return VirtuosoResult(
            status=_map_status(r.status),
            output=getattr(r, "output", "") or "",
            errors=list(getattr(r, "errors", []) or []),
            warnings=list(getattr(r, "warnings", []) or []),
            metadata={"path": str(p)},
        )


class VBLSpectre(SpectreRunner):
    def __init__(self, profile: str | None = None) -> None:
        from virtuoso_bridge.spectre.runner import (  # type: ignore
            SpectreSimulator,
            spectre_mode_args,
        )

        self._SpectreSimulator = SpectreSimulator
        self._mode_args = spectre_mode_args
        self._profile = profile

    def _sim(self, work_dir: Path | None, mode: str, timeout_s: float):
        kwargs: dict[str, Any] = {
            "spectre_args": self._mode_args(mode),
            "work_dir": str(work_dir or Path("./zta_spectre_out")),
            "output_format": "psfascii",
            "timeout": timeout_s,
        }
        if self._profile:
            return self._SpectreSimulator.from_env(profile=self._profile, **kwargs)
        return self._SpectreSimulator.from_env(**kwargs)

    def run(
        self,
        netlist: str | Path,
        *,
        mode: str = "ax",
        timeout_s: float = 3600.0,
        params: dict[str, Any] | None = None,
        work_dir: str | Path | None = None,
    ) -> SimulationResult:
        params = params or {}
        path = Path(netlist)
        wd = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="zta_spectre_"))
        wd.mkdir(parents=True, exist_ok=True)

        if path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
            baked = _bake_params(text, params)
            run_path = wd / f"{path.stem}__baked.scs"
            run_path.write_text(baked, encoding="utf-8")
        else:
            # Treat netlist arg as inline content
            baked = _bake_params(str(netlist), params)
            run_path = wd / "inline__baked.scs"
            run_path.write_text(baked, encoding="utf-8")

        sim = self._sim(wd, mode, timeout_s)
        try:
            r = sim.run_simulation(run_path, {})
        finally:
            if hasattr(sim, "shutdown"):
                try:
                    sim.shutdown()
                except Exception:  # noqa: BLE001
                    pass

        return SimulationResult(
            status=_map_status(r.status),
            tool_version=getattr(r, "tool_version", None),
            data=dict(getattr(r, "data", {}) or {}),
            errors=list(getattr(r, "errors", []) or []),
            warnings=list(getattr(r, "warnings", []) or []),
            metadata={
                **dict(getattr(r, "metadata", {}) or {}),
                "backend": "virtuoso_bridge",
                "mode": mode,
                "netlist": str(run_path),
            },
        )


class VirtuosoBridgeBackend(BridgeBackend):
    name = "virtuoso_bridge"

    def virtuoso(self, profile: str | None = None) -> VirtuosoRunner:
        return VBLVirtuoso(profile=profile)

    def spectre(self, profile: str | None = None) -> SpectreRunner:
        return VBLSpectre(profile=profile)
