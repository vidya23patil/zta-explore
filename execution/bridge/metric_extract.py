"""Reduce simulation data / PSF dicts to ScalarMetrics — never ship series to LLM/KG."""

from __future__ import annotations

import math
from typing import Any

from zta.models import ScalarMetrics


def _first_float(data: dict[str, Any], keys: list[str]) -> float | None:
    for k in keys:
        if k in data and data[k] is not None:
            v = data[k]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if math.isnan(float(v)):
                    continue
                return float(v)
            if isinstance(v, list) and v:
                try:
                    return float(v[-1])
                except (TypeError, ValueError):
                    continue
    return None


def extract_scalars(
    data: dict[str, Any],
    *,
    corner: str = "TT_nominal",
) -> ScalarMetrics:
    """Pull discrete FOMs from SimulationResult.data or Maestro read_results dict."""
    pm = _first_float(
        data,
        ["phase_margin", "PM", "stb_phase_margin", "LoopGain_PM", "pm"],
    )
    gain = _first_float(
        data,
        ["dc_gain", "gain_db", "Gain", "Av_db", "DCGain"],
    )
    gm = _first_float(data, ["gain_margin", "GM", "stb_gain_margin"])
    ugb = _first_float(data, ["ugb_hz", "ugb", "UGF", "fu", "unity_gain_freq"])
    power = _first_float(data, ["power_mw", "power", "Pdiss", "p_diss"])

    # Optional: estimate PM from crude Bode if series present and PM missing
    if pm is None and "freq" in data and "ac_db20_vout" in data:
        pm = _estimate_phase_margin_proxy(data)

    extra: dict[str, float] = {}
    for k, v in data.items():
        if ":" in str(k) and isinstance(v, (int, float)):
            extra[str(k)] = float(v)

    return ScalarMetrics(
        phase_margin=pm,
        gain_db=gain,
        gain_margin=gm,
        ugb_hz=ugb,
        power_mw=power,
        corner=corner,
        extra=extra,
    )


def _estimate_phase_margin_proxy(data: dict[str, Any]) -> float | None:
    """Very rough stand-in when only mag series exists (stub/backends)."""
    try:
        mag = data["ac_db20_vout"]
        if not mag:
            return None
        # Distance of mag curve from 0 dB crossing proxy
        ug_idx = min(range(len(mag)), key=lambda i: abs(mag[i]))
        # Fake PM from slope position — demo only
        return max(20.0, min(90.0, 60.0 - 0.1 * ug_idx))
    except Exception:  # noqa: BLE001
        return None


def series_keys_to_drop(data: dict[str, Any]) -> list[str]:
    """Identify large series keys that must not enter Exception/LLM payloads."""
    drop: list[str] = []
    for k, v in data.items():
        if isinstance(v, list) and len(v) > 32:
            drop.append(k)
    return drop


def slim_for_exception(data: dict[str, Any]) -> dict[str, Any]:
    """Keep only scalars + short values for token-gated diagnosis."""
    out: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, list):
            if len(v) <= 8:
                out[k] = v
            else:
                out[f"{k}__len"] = len(v)
            continue
        if isinstance(v, (int, float, str, bool)) or v is None:
            out[k] = v
    return out
