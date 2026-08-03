"""YAML-driven artifact filtering — virtuoso-bridge snapshot_filter pattern.

Deterministic, 0 tokens. Prevents multi-GB dumps from entering Exception plane.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Prefer stdlib; optional PyYAML if installed
try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None

_DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "artifact_filter.yaml"

_NEVER_DEFAULT = ("*.raw", "wavedb/**", "modelParameter.info")


@dataclass
class FilterConfig:
    never_pull_globs: list[str]
    max_log_bytes: int
    netlist_keep: list[str]
    psf_keep: list[str]
    spectre_defaults: dict[str, Any]

    @classmethod
    def load(cls, path: Path | None = None) -> FilterConfig:
        cfg_path = path or _DEFAULT_CONFIG
        data: dict[str, Any] = {}
        if cfg_path.exists() and yaml is not None:
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        elif cfg_path.exists():
            # Minimal parse without PyYAML: extract never_pull lines
            text = cfg_path.read_text(encoding="utf-8")
            never = re.findall(r'-\s+"?([^"\n#]+\.raw[^"\n#]*)"?', text)
            data = {"policy": {"never_pull_globs": never or list(_NEVER_DEFAULT)}}

        policy = data.get("policy") or {}
        net = data.get("per_point_netlist") or {}
        psf = data.get("per_point_psf") or {}
        return cls(
            never_pull_globs=list(policy.get("never_pull_globs") or _NEVER_DEFAULT),
            max_log_bytes=int(policy.get("max_log_bytes_for_exception") or 4000),
            netlist_keep=list(net.get("keep") or ["netlist", "input.scs"]),
            psf_keep=list(psf.get("keep") or ["spectre.out", "logFile", "dcOp.dc"]),
            spectre_defaults=dict(data.get("spectre_defaults") or {}),
        )


def _matches_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(name, pat.rstrip("/")) for pat in patterns)


def is_forbidden_artifact(path: str | Path, cfg: FilterConfig | None = None) -> bool:
    cfg = cfg or FilterConfig.load()
    p = Path(path)
    parts = p.parts
    if "wavedb" in parts:
        return True
    return _matches_any(p.name, cfg.never_pull_globs) or _matches_any(str(p), cfg.never_pull_globs)


def select_run_artifacts(
    run_dir: str | Path,
    cfg: FilterConfig | None = None,
) -> dict[str, list[Path]]:
    """List high-signal files under a Maestro/Spectre point directory."""
    cfg = cfg or FilterConfig.load()
    root = Path(run_dir)
    found: dict[str, list[Path]] = {"netlist": [], "psf": [], "logs": [], "skipped": []}
    if not root.exists():
        return found

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if is_forbidden_artifact(path, cfg):
            found["skipped"].append(path)
            continue
        rel = path.relative_to(root)
        parent = path.parent.name.lower()
        name = path.name
        if parent == "netlist" or name in cfg.netlist_keep:
            if name in cfg.netlist_keep or _matches_any(name, cfg.netlist_keep):
                found["netlist"].append(path)
        elif parent == "psf" or any(fnmatch.fnmatch(name, g) for g in cfg.psf_keep):
            if _matches_any(name, cfg.psf_keep) or name in cfg.psf_keep:
                found["psf"].append(path)
        elif name in ("spectre.out", "logFile", "si.foregnd.log"):
            found["logs"].append(path)
    return found


def truncate_log_for_exception(text: str, cfg: FilterConfig | None = None) -> str:
    cfg = cfg or FilterConfig.load()
    if len(text.encode("utf-8", errors="replace")) <= cfg.max_log_bytes:
        return text
    # Keep tail (Spectre fatals usually at end)
    encoded = text.encode("utf-8", errors="replace")
    return encoded[-cfg.max_log_bytes :].decode("utf-8", errors="replace")
