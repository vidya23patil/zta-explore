"""Stub backend for CI and offline demos — no Cadence license required."""

from __future__ import annotations

import hashlib
import math
import random
from pathlib import Path
from typing import Any

from zta.execution.bridge.protocol import BridgeBackend, SpectreRunner, VirtuosoRunner
from zta.execution.bridge.results import ExecutionStatus, SimulationResult, VirtuosoResult


class StubVirtuoso(VirtuosoRunner):
    def ensure_ready(self, timeout: int = 10) -> VirtuosoResult:
        return VirtuosoResult(status=ExecutionStatus.SUCCESS, output="t", metadata={"backend": "stub"})

    def execute_skill(self, skill_code: str, timeout: float = 30.0) -> VirtuosoResult:
        code = skill_code.strip()
        if "raise_error" in code or "RB_FORCE_FAIL" in code:
            return VirtuosoResult(
                status=ExecutionStatus.FAILURE,
                errors=["Stub SKILL failure injected"],
                output="nil",
            )
        if code in ("1+2", "1 + 2"):
            return VirtuosoResult(status=ExecutionStatus.SUCCESS, output="3")
        return VirtuosoResult(
            status=ExecutionStatus.SUCCESS,
            output="t",
            metadata={"skill_len": len(code)},
        )

    def load_il(self, path: str | Path, timeout: float = 120.0) -> VirtuosoResult:
        p = Path(path)
        if not p.exists():
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"IL file not found: {p}"],
            )
        return VirtuosoResult(
            status=ExecutionStatus.SUCCESS,
            output="t",
            metadata={"loaded": str(p)},
        )


class StubSpectre(SpectreRunner):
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
        text = ""
        path = Path(netlist) if netlist else None
        if path and path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
        elif isinstance(netlist, str) and not Path(netlist).exists():
            text = netlist

        blob = f"{text}|{sorted(params.items())}|{mode}".encode()
        rng = random.Random(int(hashlib.sha256(blob).hexdigest()[:16], 16))

        if "FORCE_SINGULAR" in text or params.get("_force_fail") == 1:
            return SimulationResult(
                status=ExecutionStatus.FAILURE,
                errors=[
                    "Fatal error: Singular matrix found when trying to solve DC operating point.",
                    "Possible floating node: Net_04",
                    "Internal timestep too small near t=0.",
                ],
                metadata={"mode": mode, "backend": "stub"},
            )

        # Toy AC/Op metrics: prefer explicit params (optimizer mutates these).
        # Fall back to netlist text only when a key is absent from params.
        import re

        def _from_text(key: str, default: float) -> float:
            m = re.search(rf"{key}\s*=\s*([0-9.eE+-]+)", text)
            return float(m.group(1)) if m else default

        cc = float(params["Cc"]) if "Cc" in params else _from_text("Cc", 1e-12)
        w_keys = [k for k in params if str(k).endswith("_W") or k == "W"]
        l_keys = [k for k in params if str(k).endswith("_L") or k == "L"]
        if w_keys:
            w = sum(float(params[k]) for k in w_keys)
        elif "W" in params:
            w = float(params["W"])
        else:
            w = _from_text("M1_W", 10e-6)
        if l_keys:
            l = sum(float(params[k]) for k in l_keys) / len(l_keys)
        elif "L" in params:
            l = float(params["L"])
        else:
            l = _from_text("M1_L", 0.18e-6)

        phase_margin = 35.0 + 1.5e13 * cc + 1e7 * l + rng.uniform(-2, 2)
        gain_db = 55.0 + 0.5e6 * w - 0.8e13 * cc + rng.uniform(-1.5, 1.5)
        ugb = 1e6 * (w / max(l, 1e-9)) / (1 + 1e12 * cc)
        power_mw = 0.1 + 1e4 * w

        # Minimal synthetic series (callers should reduce to scalars)
        freqs = [10 ** (i / 10) for i in range(20, 80)]
        mag = [gain_db - 20 * math.log10(max(f / max(ugb, 1.0), 1e-12)) for f in freqs]

        return SimulationResult(
            status=ExecutionStatus.SUCCESS,
            data={
                "phase_margin": round(phase_margin, 4),
                "dc_gain": round(gain_db, 4),
                "gain_db": round(gain_db, 4),
                "ugb_hz": float(ugb),
                "power_mw": round(power_mw, 4),
                "M0:gm": 1.9e-4 * (w / 1e-6),
                "freq": freqs,
                "ac_db20_vout": mag,
            },
            metadata={
                "mode": mode,
                "backend": "stub",
                "timeout_s": timeout_s,
                "work_dir": str(work_dir) if work_dir else None,
            },
        )


class StubBackend(BridgeBackend):
    name = "stub"

    def virtuoso(self, profile: str | None = None) -> VirtuosoRunner:
        return StubVirtuoso()

    def spectre(self, profile: str | None = None) -> SpectreRunner:
        return StubSpectre()
