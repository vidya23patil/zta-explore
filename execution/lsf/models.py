"""LSF job models — Execution plane, structured tracking."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    PENDING = "PEND"
    RUNNING = "RUN"
    SUSPENDED = "PSUSP"  # or USUSP/SSUSP — normalized
    DONE = "DONE"
    EXIT = "EXIT"
    UNKNOWN = "UNKNOWN"
    NOT_FOUND = "NOT_FOUND"


class WaitMode(str, Enum):
    """How the activity interacts with LSF after bsub."""

    NONE = "none"  # async: return job_id immediately
    BWAIT = "bwait"  # bwait -w 'ended(jobid)'
    BWAIT_ALL = "bwait_all"  # wait for a set of job ids
    POLL = "poll"  # bjobs polling only (no bwait binary)


class JobRecord(BaseModel):
    """Tracked job + log paths for audit / Exception plane."""

    job_id: str
    job_name: str
    queue: str
    scenario: str = ""
    status: JobStatus = JobStatus.PENDING
    submit_time: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    end_time: str | None = None
    exit_code: int | None = None
    stdout_path: str = ""
    stderr_path: str = ""
    meta_path: str = ""
    work_dir: str = ""
    command: str = ""
    workflow_id: str = ""
    design_id: str = ""
    host: str = ""
    from_host: str = ""
    exec_host: str = ""
    secondary_logs: list[str] = Field(default_factory=list)
    bsub_args: list[str] = Field(default_factory=list)
    dependency: str = ""
    error_message: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)

    def mark_finished(
        self,
        status: JobStatus,
        exit_code: int | None = None,
        error_message: str = "",
    ) -> None:
        self.status = status
        self.exit_code = exit_code
        self.end_time = datetime.now(timezone.utc).isoformat()
        if error_message:
            self.error_message = error_message

    @property
    def ok(self) -> bool:
        return self.status == JobStatus.DONE and (self.exit_code in (None, 0))

    @property
    def log_paths(self) -> list[str]:
        paths = [p for p in (self.stdout_path, self.stderr_path) if p]
        paths.extend(self.secondary_logs)
        return paths


class LsfSubmitRequest(BaseModel):
    """Inputs to bsub (scenario fills queue/wait defaults)."""

    command: str
    scenario: str = "sync_wait"
    queue_key: str | None = None  # ZTA logical key (spectre, pex, …)
    bsub_queue: str | None = None  # physical LSF queue; overrides config if set
    job_name: str = ""
    work_dir: str = ""
    workflow_id: str = ""
    design_id: str = ""
    # Extra bsub flags e.g. ["-R", "span[hosts=1]"]
    extra_bsub_args: list[str] = Field(default_factory=list)
    # For dependency_chain: parent LSF job id
    parent_job_id: str | None = None
    # Environment exports for the job
    env: dict[str, str] = Field(default_factory=dict)
    # Pre-created script path (if empty, client writes a wrapper)
    script_path: str | None = None
    # Optional job array: "1-16" → bsub -J name[1-16]
    array_spec: str | None = None
    # Override wait mode from scenario
    wait_mode: WaitMode | None = None
    max_wait_s: int | None = None


class LsfSubmitResult(BaseModel):
    """Result of submit and optional wait."""

    record: JobRecord
    waited: bool = False
    wait_mode: WaitMode = WaitMode.NONE
    # When fan-out returns multiple
    children: list[JobRecord] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        if self.children:
            return all(c.ok for c in self.children)
        if not self.waited:
            # async submit success = accepted by LSF
            return self.record.status in (
                JobStatus.PENDING,
                JobStatus.RUNNING,
                JobStatus.DONE,
            ) and bool(self.record.job_id)
        return self.record.ok
