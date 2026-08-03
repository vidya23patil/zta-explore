"""Black-box optimization for Execution Plane (0 tokens).

Patterns from virtuoso-bridge-lite skills/optimizer (TuRBO / scipy):
- evaluation is a black box (Spectre / Maestro / model)
- objective returns a finite scalar; failures → large penalty (never nan/inf)
- LLM is never asked "what W/L next?"
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from zta.models import NetlistState, ScalarMetrics

FAILURE_PENALTY = 1e6


@dataclass
class OptBounds:
    names: list[str]
    lower: list[float]
    upper: list[float]

    def clip(self, values: dict[str, float]) -> dict[str, float]:
        out = dict(values)
        for n, lo, hi in zip(self.names, self.lower, self.upper):
            if n in out:
                out[n] = min(max(out[n], lo), hi)
        return out


@dataclass
class OptStepResult:
    params: dict[str, float]
    objective: float
    metrics: dict[str, Any] = field(default_factory=dict)
    feasible: bool = False


def scalar_objective(
    metrics: ScalarMetrics,
    specs: dict[str, float],
    *,
    weights: dict[str, float] | None = None,
) -> float:
    """Minimize: constraint violations + soft power (if present).

    Returns FAILURE_PENALTY if metrics incomplete.
    """
    if metrics.phase_margin is None or metrics.gain_db is None:
        return FAILURE_PENALTY

    w = weights or {}
    pm_min = specs.get("phase_margin_min", 60.0)
    gain_min = specs.get("gain_db_min", 40.0)

    pm_viol = max(0.0, pm_min - metrics.phase_margin)
    gain_viol = max(0.0, gain_min - metrics.gain_db)
    power = metrics.power_mw or 0.0

    obj = (
        w.get("pm", 10.0) * pm_viol**2
        + w.get("gain", 5.0) * gain_viol**2
        + w.get("power", 0.01) * power
    )
    # Prefer finite always
    if obj != obj or obj == float("inf"):  # NaN/inf guard
        return FAILURE_PENALTY
    return float(obj)


def coordinate_ascent_step(
    state: NetlistState,
    metrics: ScalarMetrics,
    specs: dict[str, float],
    bounds: OptBounds | None = None,
) -> NetlistState:
    """Deterministic local step (no GP). Safe default when TuRBO not installed."""
    params = dict(state.params)
    pm_target = specs.get("phase_margin_min", 60.0)
    gain_target = specs.get("gain_db_min", 40.0)

    if metrics.phase_margin is not None and metrics.phase_margin < pm_target:
        params["Cc"] = params.get("Cc", 1e-12) * 1.15
        for k in list(params):
            if k.endswith("_L"):
                params[k] *= 1.05
    if metrics.gain_db is not None and metrics.gain_db < gain_target:
        for k in list(params):
            if k.endswith("_W"):
                params[k] *= 1.08
        params["Cc"] = params.get("Cc", 1e-12) * 0.95

    params["Cc"] = float(min(max(params.get("Cc", 1e-12), 0.1e-12), 20e-12))
    if bounds:
        params = bounds.clip(params)

    return state.model_copy(update={"params": params, "revision": state.revision + 1})


def apply_params_to_template(template: str, params: dict[str, float]) -> str:
    """Replace @@NAME@@ tokens (virtuoso-bridge optimizer pattern)."""
    text = template
    for name, val in params.items():
        text = text.replace(f"@@{name}@@", f"{val:.6g}")
    return text


def safe_evaluate(
    evaluate_fn: Callable[[dict[str, float]], ScalarMetrics | dict[str, Any]],
    params: dict[str, float],
    specs: dict[str, float],
) -> OptStepResult:
    """Wrap evaluate so optimizers never see nan/inf (VBL optimizer skill)."""
    try:
        raw = evaluate_fn(params)
        metrics = (
            raw if isinstance(raw, ScalarMetrics) else ScalarMetrics.model_validate(raw)
        )
        obj = scalar_objective(metrics, specs)
        return OptStepResult(
            params=params,
            objective=obj,
            metrics=metrics.model_dump(),
            feasible=metrics.meets_specs(specs),
        )
    except Exception as exc:  # noqa: BLE001
        return OptStepResult(
            params=params,
            objective=FAILURE_PENALTY,
            metrics={"error": str(exc)},
            feasible=False,
        )
