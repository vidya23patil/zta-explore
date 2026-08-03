"""Live LSF cluster snapshot via ``bqueues`` (and light ``bhosts``).

Used by the orchestrator resource judge as structured context — never sent
as free-form multi-MB dumps. Stub/canned data for CI without LSF.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from zta.execution.lsf.config import load_lsf_config, resolve_queue


class LsfQueueSnapshot(BaseModel):
    """One queue row from bqueues — scalars only."""

    name: str
    status: str = ""  # e.g. Open:Active, Closed, Inactive
    priority: int | None = None
    max_jobs: int | None = None
    njobs: int = 0
    pend: int = 0
    run: int = 0
    susp: int = 0
    # Derived load score (lower = better to submit)
    load_score: float = 0.0
    open_active: bool = True
    # Optional: mapped ZTA logical keys that target this physical queue
    zta_keys: list[str] = Field(default_factory=list)
    raw: dict[str, str] = Field(default_factory=dict)

    def recompute_load(self) -> None:
        # Prefer queues with capacity and fewer pending
        pend_w, run_w = 3.0, 0.5
        self.load_score = pend_w * self.pend + run_w * self.run
        if not self.open_active:
            self.load_score += 1e6
        if self.max_jobs is not None and self.max_jobs > 0:
            fill = self.njobs / self.max_jobs
            self.load_score += 10.0 * fill


class LsfHostBrief(BaseModel):
    name: str
    status: str = ""
    max_slots: int | None = None
    run_slots: int = 0


class ClusterSnapshot(BaseModel):
    """Structured farm state for the judge (LLM or heuristic)."""

    captured_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    source: str = "stub"  # bqueues | stub | canned | error
    queues: list[LsfQueueSnapshot] = Field(default_factory=list)
    hosts_available: int | None = None
    hosts_sample: list[LsfHostBrief] = Field(default_factory=list)
    error: str = ""
    # ZTA logical key → physical bsub -q name from config
    logical_to_physical: dict[str, str] = Field(default_factory=dict)
    # Physical queue → current stats (name lookup)
    by_name: dict[str, LsfQueueSnapshot] = Field(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        self.by_name = {q.name: q for q in self.queues}

    def slim_for_llm(self, max_queues: int = 24) -> dict[str, Any]:
        """Compact JSON for LLM judge — sorted by load, open queues first."""
        qs = sorted(self.queues, key=lambda q: (not q.open_active, q.load_score, q.name))
        return {
            "captured_at": self.captured_at,
            "source": self.source,
            "logical_to_physical": self.logical_to_physical,
            "hosts_available": self.hosts_available,
            "queues": [
                {
                    "name": q.name,
                    "status": q.status,
                    "open_active": q.open_active,
                    "pend": q.pend,
                    "run": q.run,
                    "njobs": q.njobs,
                    "max_jobs": q.max_jobs,
                    "load_score": round(q.load_score, 2),
                    "zta_keys": q.zta_keys,
                }
                for q in qs[:max_queues]
            ],
            "error": self.error or None,
        }


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, ClusterSnapshot]] = {}
_CACHE_TTL_S = float(os.environ.get("ZTA_BQUEUES_CACHE_TTL_S", "30"))


def get_cluster_snapshot(*, force_refresh: bool = False) -> ClusterSnapshot:
    """Return live or stub cluster snapshot (cached ~30s)."""
    now = time.time()
    if not force_refresh and "default" in _CACHE:
        ts, snap = _CACHE["default"]
        if now - ts < _CACHE_TTL_S:
            return snap

    snap = fetch_cluster_snapshot()
    _CACHE["default"] = (now, snap)
    return snap


def clear_snapshot_cache() -> None:
    _CACHE.clear()


def fetch_cluster_snapshot() -> ClusterSnapshot:
    logical = _logical_map()
    canned = os.environ.get("ZTA_BQUEUES_CANNED")
    if canned:
        return _parse_bqueues_text(canned, source="canned", logical=logical)

    mode = (os.environ.get("ZTA_LSF_MODE") or "auto").lower()
    if mode in ("stub", "mock", "off") or (
        mode == "auto" and not shutil.which("bqueues")
    ):
        return _stub_snapshot(logical)

    try:
        text = _run_bqueues()
        snap = _parse_bqueues_text(text, source="bqueues", logical=logical)
        # optional host count
        if shutil.which("bhosts"):
            try:
                snap.hosts_available = _count_ok_hosts()
            except Exception:  # noqa: BLE001
                pass
        return snap
    except Exception as exc:  # noqa: BLE001
        stub = _stub_snapshot(logical)
        stub.source = "error"
        stub.error = str(exc)
        return stub


def _logical_map() -> dict[str, str]:
    cfg = load_lsf_config()
    out: dict[str, str] = {}
    for key in (cfg.get("queues") or {}):
        try:
            q = resolve_queue(cfg, key)
            phys = str(q.get("bsub_queue") or key)
            out[key] = phys
        except Exception:  # noqa: BLE001
            out[key] = key
    return out


def _run_bqueues() -> str:
    # Prefer wide machine-oriented output when supported
    for args in (
        ["bqueues", "-w"],
        ["bqueues"],
        ["bqueues", "-o", "queue_name status maxjobs njobs pend run susp"],
    ):
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return proc.stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError("bqueues failed or produced no output")


def _count_ok_hosts() -> int:
    proc = subprocess.run(
        ["bhosts", "-w"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    n = 0
    for line in (proc.stdout or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1].upper() in ("OK", "ok"):
            n += 1
    return n


def _stub_snapshot(logical: dict[str, str]) -> ClusterSnapshot:
    """Synthetic queues matching ZTA config — for laptop/CI."""
    queues: list[LsfQueueSnapshot] = []
    # Distinct physical names; if multiple logical map to same phys, one row
    seen: set[str] = set()
    load_seed = {
        "interactive": (0, 1),
        "spectre": (2, 10),
        "spectre_pvt": (8, 40),
        "pex": (1, 5),
        "optimize": (0, 2),
    }
    for zta_key, phys in logical.items():
        if phys in seen:
            # attach zta_key to existing
            for q in queues:
                if q.name == phys:
                    if zta_key not in q.zta_keys:
                        q.zta_keys.append(zta_key)
            continue
        seen.add(phys)
        pend, run = load_seed.get(zta_key, (1, 5))
        # env override for tests: ZTA_STUB_QUEUE_LOAD=spectre:pend=20,run=5;...
        env_load = os.environ.get("ZTA_STUB_QUEUE_LOAD", "")
        if env_load:
            for part in env_load.split(";"):
                if not part.strip():
                    continue
                name, _, rest = part.partition(":")
                if name.strip() not in (phys, zta_key):
                    continue
                for kv in rest.split(","):
                    k, _, v = kv.partition("=")
                    if k.strip() == "pend":
                        pend = int(v)
                    if k.strip() == "run":
                        run = int(v)
        q = LsfQueueSnapshot(
            name=phys,
            status="Open:Active",
            priority=30,
            max_jobs=None,
            njobs=pend + run,
            pend=pend,
            run=run,
            susp=0,
            open_active=True,
            zta_keys=[zta_key],
        )
        q.recompute_load()
        queues.append(q)

    # Ensure common names exist even if config minimal
    for name, pend, run in (
        ("interactive", 0, 0),
        ("spectre", 3, 12),
        ("normal", 1, 4),
    ):
        if name not in {q.name for q in queues}:
            q = LsfQueueSnapshot(
                name=name,
                status="Open:Active",
                njobs=pend + run,
                pend=pend,
                run=run,
                open_active=True,
            )
            q.recompute_load()
            queues.append(q)

    return ClusterSnapshot(
        source="stub",
        queues=queues,
        hosts_available=16,
        logical_to_physical=logical,
    )


# ---------------------------------------------------------------------------
# Parse bqueues text
# ---------------------------------------------------------------------------

def _parse_bqueues_text(
    text: str,
    *,
    source: str,
    logical: dict[str, str],
) -> ClusterSnapshot:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ClusterSnapshot(source=source, error="empty bqueues", logical_to_physical=logical)

    # Invert logical map: physical → [zta keys]
    phys_to_zta: dict[str, list[str]] = {}
    for zta, phys in logical.items():
        phys_to_zta.setdefault(phys, []).append(zta)

    header_idx = 0
    for i, ln in enumerate(lines):
        if re.search(r"QUEUE_NAME|QUEUE\s+NAME|queue_name", ln, re.I):
            header_idx = i
            break

    header = lines[header_idx]
    cols = _split_cols(header)
    col_map = {_norm(c): i for i, c in enumerate(cols)}

    queues: list[LsfQueueSnapshot] = []
    for ln in lines[header_idx + 1 :]:
        if ln.startswith("-") or ln.lower().startswith("no "):
            continue
        parts = _split_cols(ln)
        if not parts:
            continue
        name = parts[0]
        if name.upper() in ("QUEUE_NAME", "QUEUE"):
            continue

        def col(*names: str, default: str = "") -> str:
            for n in names:
                idx = col_map.get(_norm(n))
                if idx is not None and idx < len(parts):
                    return parts[idx]
            return default

        status = col("STATUS", "STAT", "status", default="")
        if not status and len(parts) > 2:
            status = parts[2] if not parts[2].isdigit() else parts[1]

        def as_int(s: str) -> int | None:
            s = (s or "").strip()
            if s in ("", "-", "unlimited", "ULIM"):
                return None
            try:
                return int(float(s))
            except ValueError:
                return None

        # Classic layout: QUEUE_NAME PRIO STATUS MAX JL/U JL/P JL/H NJOBS PEND RUN SUSP
        if "pend" not in col_map and len(parts) >= 10:
            prio = as_int(parts[1])
            status = parts[2]
            maxj = as_int(parts[3])
            njobs = as_int(parts[7]) or 0
            pend = as_int(parts[8]) or 0
            run = as_int(parts[9]) or 0
            susp = as_int(parts[10]) if len(parts) > 10 else 0
            susp = susp or 0
        else:
            prio = as_int(col("PRIO", "PRIORITY", "prio"))
            maxj = as_int(col("MAX", "MAXJOBS", "maxjobs", "max"))
            njobs = as_int(col("NJOBS", "njobs", "NJOBS")) or 0
            pend = as_int(col("PEND", "pend")) or 0
            run = as_int(col("RUN", "run")) or 0
            susp = as_int(col("SUSP", "susp")) or 0

        open_active = _is_open_active(status)
        q = LsfQueueSnapshot(
            name=name,
            status=status,
            priority=prio,
            max_jobs=maxj,
            njobs=njobs,
            pend=pend,
            run=run,
            susp=susp or 0,
            open_active=open_active,
            zta_keys=list(phys_to_zta.get(name, [])),
            raw={"line": ln[:200]},
        )
        q.recompute_load()
        queues.append(q)

    return ClusterSnapshot(
        source=source,
        queues=queues,
        logical_to_physical=logical,
    )


def _is_open_active(status: str) -> bool:
    s = (status or "").lower()
    if not s:
        return True
    if "closed" in s or "inactive" in s or "inact" in s:
        return False
    if "open" in s or "active" in s:
        return True
    # some sites use "Active" only
    return "close" not in s


def _norm(c: str) -> str:
    return re.sub(r"[^a-z0-9]", "", c.lower())


def _split_cols(line: str) -> list[str]:
    return re.split(r"\s+", line.strip())


# ---------------------------------------------------------------------------
# Queue selection for judge
# ---------------------------------------------------------------------------

# Preferred physical name fragments for each ZTA logical key
_LOGICAL_HINTS: dict[str, list[str]] = {
    "interactive": ["interactive", "short", "express", "debug"],
    "spectre": ["spectre", "analog", "spice", "normal", "batch"],
    "spectre_pvt": ["pvt", "spectre", "parallel", "throughput", "normal"],
    "pex": ["pex", "calibre", "layout", "long"],
    "optimize": ["optimize", "spectre", "long", "batch"],
}


def select_physical_queue(
    logical_key: str,
    snapshot: ClusterSnapshot,
    *,
    cores: int = 1,
    memory_mb: int = 4096,
) -> tuple[str, LsfQueueSnapshot | None, str]:
    """Pick best open physical queue for a ZTA logical key.

    Returns (physical_queue_name, snapshot_row|None, reason).
    """
    preferred_phys = snapshot.logical_to_physical.get(logical_key, logical_key)

    candidates: list[LsfQueueSnapshot] = []
    # 1) exact config mapping
    if preferred_phys in snapshot.by_name:
        candidates.append(snapshot.by_name[preferred_phys])

    # 2) queues tagged with this zta key
    for q in snapshot.queues:
        if logical_key in q.zta_keys and q not in candidates:
            candidates.append(q)

    # 3) name hint match
    hints = _LOGICAL_HINTS.get(logical_key, [logical_key])
    for q in snapshot.queues:
        lname = q.name.lower()
        if any(h in lname for h in hints) and q not in candidates:
            candidates.append(q)

    # 4) any open queue as last resort
    open_qs = [q for q in snapshot.queues if q.open_active]
    if not candidates:
        candidates = open_qs

    # Filter closed
    open_cands = [q for q in candidates if q.open_active]
    if not open_cands:
        # fall back to preferred name even if unknown to bqueues
        return preferred_phys, snapshot.by_name.get(preferred_phys), (
            f"no open candidate; using configured {preferred_phys}"
        )

    # Prefer exact preferred if open
    for q in open_cands:
        if q.name == preferred_phys:
            # still allow diversion if preferred is heavily loaded vs alternative
            alt = min(open_cands, key=lambda x: x.load_score)
            if alt.name != q.name and alt.load_score + 5 < q.load_score:
                return alt.name, alt, (
                    f"diverted from busy {q.name} (pend={q.pend}) "
                    f"to {alt.name} (pend={alt.pend})"
                )
            return q.name, q, f"configured queue {q.name} open (pend={q.pend})"

    best = min(open_cands, key=lambda x: x.load_score)
    return best.name, best, (
        f"best open match for {logical_key}: {best.name} "
        f"(pend={best.pend} run={best.run} load={best.load_score:.1f})"
    )


def apply_snapshot_to_decision(
    decision: Any,
    snapshot: ClusterSnapshot,
    *,
    logical_key: str | None = None,
) -> Any:
    """Mutate ResourceDecision with live physical queue + snapshot metadata."""
    from zta.orchestration.models import Placement, ResourceDecision

    if not isinstance(decision, ResourceDecision):
        return decision
    if decision.placement != Placement.LSF:
        decision.extra = {
            **decision.extra,
            "cluster_source": snapshot.source,
            "cluster_queues_seen": len(snapshot.queues),
        }
        return decision

    key = logical_key or decision.queue_key
    # Honour LLM/human physical pick if open; still divert if extremely loaded
    if decision.bsub_queue:
        preferred = decision.bsub_queue
        row = snapshot.by_name.get(preferred)
        if row and row.open_active:
            alt_name, alt_row, alt_reason = select_physical_queue(
                key, snapshot, cores=decision.cores, memory_mb=decision.memory_mb
            )
            if (
                alt_row
                and alt_name != preferred
                and alt_row.load_score + 8 < row.load_score
            ):
                phys, row, reason = alt_name, alt_row, (
                    f"llm pick {preferred} overloaded; {alt_reason}"
                )
            else:
                phys, reason = preferred, f"using requested queue {preferred}"
        else:
            phys, row, reason = select_physical_queue(
                key, snapshot, cores=decision.cores, memory_mb=decision.memory_mb
            )
            if row is None and preferred:
                phys, reason = preferred, f"queue {preferred} not in bqueues; passthrough"
    else:
        phys, row, reason = select_physical_queue(
            key, snapshot, cores=decision.cores, memory_mb=decision.memory_mb
        )

    decision.bsub_queue = phys
    decision.extra = {
        **decision.extra,
        "cluster_source": snapshot.source,
        "queue_select_reason": reason,
        "queue_pend": row.pend if row else None,
        "queue_run": row.run if row else None,
        "queue_load_score": row.load_score if row else None,
        "hosts_available": snapshot.hosts_available,
        "cluster_captured_at": snapshot.captured_at,
    }
    if row and not row.open_active:
        decision.rationale = (
            decision.rationale + f" | WARNING queue {phys} not open_active"
        )
    else:
        decision.rationale = decision.rationale + f" | queue={phys} ({reason})"
    return decision
