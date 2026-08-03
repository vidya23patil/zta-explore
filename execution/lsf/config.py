"""Load LSF queue / scenario policy from YAML with env expansion."""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

_DEFAULT = Path(__file__).resolve().parents[2] / "config" / "lsf_queues.yaml"

_ENV_PATTERN = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}"
)


def _expand(value: str) -> str:
    """Expand ${VAR} and ${VAR:-default}; also $HOME-style via os.path.expandvars."""

    def repl(m: re.Match[str]) -> str:
        key, default = m.group(1), m.group(2)
        env_val = os.environ.get(key)
        if env_val is not None and env_val != "":
            return env_val
        if default is not None:
            return default
        return m.group(0)

    expanded = _ENV_PATTERN.sub(repl, value)
    return os.path.expanduser(os.path.expandvars(expanded))


def _expand_tree(obj: Any) -> Any:
    if isinstance(obj, str):
        return _expand(obj)
    if isinstance(obj, list):
        return [_expand_tree(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand_tree(v) for k, v in obj.items()}
    return obj


@lru_cache(maxsize=4)
def load_lsf_config(path: str | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else Path(os.environ.get("ZTA_LSF_CONFIG", _DEFAULT))
    if not cfg_path.exists() or yaml is None:
        return _minimal_config()
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return _expand_tree(data)


def _minimal_config() -> dict[str, Any]:
    log_root = os.environ.get(
        "ZTA_LSF_LOG_ROOT", os.path.expanduser("~/zta_lsf_logs")
    )
    return {
        "defaults": {
            "project": "zta_ams",
            "job_name_prefix": "zta",
            "log_root": log_root,
            "runtime_limit_min": 240,
        },
        "queues": {
            "spectre": {
                "bsub_queue": os.environ.get("ZTA_LSF_Q_SPECTRE", "spectre"),
                "runtime_limit_min": 360,
                "slots": 4,
                "memory_mb": 16384,
            },
            "spectre_pvt": {
                "bsub_queue": os.environ.get("ZTA_LSF_Q_SPECTRE_PVT", "spectre"),
                "runtime_limit_min": 180,
                "slots": 2,
                "memory_mb": 8192,
            },
            "interactive": {
                "bsub_queue": os.environ.get("ZTA_LSF_Q_INTERACTIVE", "interactive"),
                "runtime_limit_min": 30,
                "slots": 1,
                "memory_mb": 4096,
            },
            "pex": {
                "bsub_queue": os.environ.get("ZTA_LSF_Q_PEX", "pex"),
                "runtime_limit_min": 720,
                "slots": 8,
                "memory_mb": 65536,
            },
        },
        "scenarios": {
            "sync_wait": {
                "queue_key": "spectre",
                "wait_mode": "bwait",
                "max_wait_s": 14400,
                "poll_fallback_s": 30,
            },
            "async_submit": {
                "queue_key": "spectre_pvt",
                "wait_mode": "none",
                "max_wait_s": 0,
            },
            "parallel_fanout": {
                "queue_key": "spectre_pvt",
                "wait_mode": "bwait_all",
                "max_wait_s": 21600,
                "poll_fallback_s": 20,
                "prefer_job_array": True,
            },
            "dependency_chain": {
                "queue_key": "spectre",
                "wait_mode": "bwait",
                "dependency_expr": "done({parent_job_id})",
                "max_wait_s": 21600,
            },
            "pex_sync": {
                "queue_key": "pex",
                "wait_mode": "bwait",
                "max_wait_s": 43200,
            },
            "interactive_sync": {
                "queue_key": "interactive",
                "wait_mode": "bwait",
                "max_wait_s": 1800,
            },
        },
        "log_layout": {
            "stdout_suffix": ".out",
            "stderr_suffix": ".err",
            "meta_suffix": ".meta.json",
            "secondary_globs": ["spectre.out", "logFile", "*.log"],
        },
        "tracking": {
            "backend": "file",
            "registry_name": "zta_lsf_registry.jsonl",
        },
    }


def resolve_queue(cfg: dict[str, Any], queue_key: str) -> dict[str, Any]:
    queues = cfg.get("queues") or {}
    if queue_key not in queues:
        raise KeyError(
            f"Unknown LSF queue_key={queue_key!r}; defined: {sorted(queues)}"
        )
    defaults = dict(cfg.get("defaults") or {})
    q = {**defaults, **queues[queue_key]}
    return q


def resolve_scenario(cfg: dict[str, Any], scenario: str) -> dict[str, Any]:
    scenarios = cfg.get("scenarios") or {}
    if scenario not in scenarios:
        raise KeyError(
            f"Unknown LSF scenario={scenario!r}; defined: {sorted(scenarios)}"
        )
    return dict(scenarios[scenario])


def log_root(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg or load_lsf_config()
    root = (cfg.get("defaults") or {}).get("log_root") or os.path.expanduser(
        "~/zta_lsf_logs"
    )
    path = Path(_expand(str(root)))
    path.mkdir(parents=True, exist_ok=True)
    return path
