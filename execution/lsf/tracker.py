"""Persistent job + log path registry (Execution plane audit trail)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Iterator

from zta.execution.lsf.config import load_lsf_config, log_root
from zta.execution.lsf.models import JobRecord, JobStatus


class JobTracker:
    """Append-only JSONL registry of LSF jobs and their log files."""

    def __init__(self, registry_path: Path | None = None) -> None:
        cfg = load_lsf_config()
        tracking = cfg.get("tracking") or {}
        name = tracking.get("registry_name") or "zta_lsf_registry.jsonl"
        root = log_root(cfg)
        self.path = registry_path or (root / name)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, job: JobRecord) -> None:
        line = job.model_dump_json()
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            meta = Path(job.meta_path) if job.meta_path else None
            if meta:
                meta.parent.mkdir(parents=True, exist_ok=True)
                meta.write_text(job.model_dump_json(indent=2), encoding="utf-8")

    def update(self, job: JobRecord) -> None:
        """Rewrite latest state: append a new line (JSONL is append-only)."""
        self.record(job)

    def iter_records(self) -> Iterator[JobRecord]:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield JobRecord.model_validate(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue

    def latest_by_job_id(self, job_id: str) -> JobRecord | None:
        found: JobRecord | None = None
        for rec in self.iter_records() or []:
            if rec.job_id == job_id:
                found = rec
        return found

    def list_by_workflow(self, workflow_id: str) -> list[JobRecord]:
        # latest state per job_id
        by_id: dict[str, JobRecord] = {}
        for rec in self.iter_records() or []:
            if rec.workflow_id == workflow_id:
                by_id[rec.job_id] = rec
        return list(by_id.values())

    def list_active(self) -> list[JobRecord]:
        by_id: dict[str, JobRecord] = {}
        for rec in self.iter_records() or []:
            by_id[rec.job_id] = rec
        return [
            r
            for r in by_id.values()
            if r.status in (JobStatus.PENDING, JobStatus.RUNNING, JobStatus.SUSPENDED)
        ]

    def collect_secondary_logs(
        self, work_dir: str | Path, globs: list[str] | None = None
    ) -> list[str]:
        cfg = load_lsf_config()
        layout = cfg.get("log_layout") or {}
        patterns = globs or list(layout.get("secondary_globs") or [])
        root = Path(work_dir)
        found: list[str] = []
        if not root.exists():
            return found
        for pattern in patterns:
            for p in root.rglob(pattern) if "**" in pattern else root.glob(pattern):
                if p.is_file():
                    found.append(str(p.resolve()))
        # also one level deep for spectre run dirs
        if not found:
            for pattern in patterns:
                for p in root.rglob(pattern):
                    if p.is_file():
                        found.append(str(p.resolve()))
        return sorted(set(found))


def read_log_tail(path: str | Path, max_bytes: int = 4000) -> str:
    """Tail a job log for Exception plane (never full multi-GB dumps)."""
    p = Path(path)
    if not p.exists():
        return ""
    data = p.read_bytes()
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", errors="replace")


def default_tracker() -> JobTracker:
    return JobTracker()
