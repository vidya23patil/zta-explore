"""LSF client: bsub / bwait / bjobs with stub mode for CI.

Scenario policy decides when to wait. All paths are tracked for log recovery.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Sequence

from zta.execution.lsf.config import (
    load_lsf_config,
    log_root,
    resolve_queue,
    resolve_scenario,
)
from zta.execution.lsf.models import (
    JobRecord,
    JobStatus,
    LsfSubmitRequest,
    LsfSubmitResult,
    WaitMode,
)
from zta.execution.lsf.tracker import JobTracker, default_tracker

_JOB_ID_RE = re.compile(r"Job\s+<(\d+)>", re.I)
_ARRAY_ID_RE = re.compile(r"Job\s+<(\d+)(?:\[\d+\-\d+\])?>", re.I)


def lsf_available() -> bool:
    if os.environ.get("ZTA_LSF_MODE", "").lower() in ("stub", "mock", "off"):
        return False
    if os.environ.get("ZTA_LSF_MODE", "").lower() in ("real", "lsf", "on"):
        return bool(shutil.which("bsub"))
    # auto
    return bool(shutil.which("bsub"))


def get_lsf_client(tracker: JobTracker | None = None) -> "LsfClient":
    if lsf_available():
        return LsfClient(tracker=tracker or default_tracker(), stub=False)
    return LsfClient(tracker=tracker or default_tracker(), stub=True)


class LsfClient:
    """Submit and track LSF jobs; honor defined queues from lsf_queues.yaml."""

    def __init__(self, tracker: JobTracker | None = None, *, stub: bool = False) -> None:
        self.tracker = tracker or default_tracker()
        self.stub = stub
        self.cfg = load_lsf_config()

    # ------------------------------------------------------------------ submit
    def submit(self, req: LsfSubmitRequest) -> LsfSubmitResult:
        scenario = resolve_scenario(self.cfg, req.scenario)
        queue_key = req.queue_key or scenario.get("queue_key") or "spectre"
        queue = resolve_queue(self.cfg, queue_key)
        wait_mode = req.wait_mode or WaitMode(scenario.get("wait_mode") or "bwait")
        max_wait_s = (
            req.max_wait_s
            if req.max_wait_s is not None
            else int(scenario.get("max_wait_s") or 0)
        )

        job_name = req.job_name or self._default_job_name(req, queue_key)
        work_dir = Path(req.work_dir or self._default_work_dir(req, job_name))
        work_dir.mkdir(parents=True, exist_ok=True)

        stdout, stderr, meta = self._log_paths(req.workflow_id, job_name)
        script = self._prepare_script(req, work_dir)

        dependency = ""
        if req.parent_job_id or scenario.get("dependency_expr"):
            expr = scenario.get("dependency_expr") or "done({parent_job_id})"
            parent = req.parent_job_id or ""
            dependency = expr.format(parent_job_id=parent)

        # Live/orchestrator physical queue wins over YAML bsub_queue
        if req.bsub_queue:
            queue = {**queue, "bsub_queue": req.bsub_queue}

        bsub_args = self._build_bsub_args(
            queue=queue,
            job_name=job_name,
            stdout=stdout,
            stderr=stderr,
            work_dir=work_dir,
            dependency=dependency,
            array_spec=req.array_spec,
            extra=req.extra_bsub_args,
        )

        if self.stub:
            job_id = self._stub_submit(script, work_dir, stdout, stderr)
        else:
            job_id = self._real_bsub(bsub_args, script, work_dir, req.env)

        record = JobRecord(
            job_id=job_id,
            job_name=job_name,
            queue=str(queue.get("bsub_queue") or queue_key),
            scenario=req.scenario,
            status=JobStatus.PENDING,
            stdout_path=str(stdout),
            stderr_path=str(stderr),
            meta_path=str(meta),
            work_dir=str(work_dir),
            command=req.command,
            workflow_id=req.workflow_id,
            design_id=req.design_id,
            bsub_args=bsub_args,
            dependency=dependency,
        )
        self.tracker.record(record)

        if wait_mode == WaitMode.NONE:
            return LsfSubmitResult(record=record, waited=False, wait_mode=wait_mode)

        finished = self.wait(
            job_id,
            mode=wait_mode if wait_mode != WaitMode.BWAIT_ALL else WaitMode.BWAIT,
            max_wait_s=max_wait_s or 3600,
            poll_s=float(scenario.get("poll_fallback_s") or 30),
        )
        # merge wait outcome into record
        record.status = finished.status
        record.exit_code = finished.exit_code
        record.end_time = finished.end_time
        record.error_message = finished.error_message
        record.exec_host = finished.exec_host
        record.secondary_logs = self.tracker.collect_secondary_logs(work_dir)
        self.tracker.update(record)
        return LsfSubmitResult(record=record, waited=True, wait_mode=wait_mode)

    def submit_many(
        self,
        requests: Sequence[LsfSubmitRequest],
        *,
        scenario: str = "parallel_fanout",
        wait: bool = True,
    ) -> LsfSubmitResult:
        """Fan-out: bsub each job; optionally bwait on all."""
        scenario_cfg = resolve_scenario(self.cfg, scenario)
        children: list[JobRecord] = []
        # Force async submit for each child
        for req in requests:
            child_req = req.model_copy(
                update={
                    "scenario": "async_submit",
                    "wait_mode": WaitMode.NONE,
                    "queue_key": req.queue_key
                    or scenario_cfg.get("queue_key")
                    or "spectre_pvt",
                }
            )
            result = self.submit(child_req)
            children.append(result.record)

        if not wait or not children:
            anchor = children[0] if children else JobRecord(job_id="", job_name="empty", queue="")
            return LsfSubmitResult(
                record=anchor,
                waited=False,
                wait_mode=WaitMode.NONE,
                children=children,
            )

        max_wait_s = int(scenario_cfg.get("max_wait_s") or 21600)
        poll_s = float(scenario_cfg.get("poll_fallback_s") or 20)
        job_ids = [c.job_id for c in children]
        self.wait_all(job_ids, max_wait_s=max_wait_s, poll_s=poll_s)

        # refresh children from tracker / bjobs
        refreshed: list[JobRecord] = []
        for c in children:
            st = self.status(c.job_id)
            c.status = st.status
            c.exit_code = st.exit_code
            c.end_time = st.end_time
            c.error_message = st.error_message
            c.secondary_logs = self.tracker.collect_secondary_logs(c.work_dir)
            self.tracker.update(c)
            refreshed.append(c)

        return LsfSubmitResult(
            record=refreshed[0],
            waited=True,
            wait_mode=WaitMode.BWAIT_ALL,
            children=refreshed,
        )

    # -------------------------------------------------------------------- wait
    def wait(
        self,
        job_id: str,
        *,
        mode: WaitMode = WaitMode.BWAIT,
        max_wait_s: float = 3600,
        poll_s: float = 30,
    ) -> JobRecord:
        if self.stub:
            return self._stub_wait(job_id)

        if mode in (WaitMode.BWAIT, WaitMode.BWAIT_ALL) and shutil.which("bwait"):
            try:
                # bwait -w 'ended(12345)'  — blocks until DONE/EXIT
                expr = f"ended({job_id})"
                subprocess.run(
                    ["bwait", "-w", expr],
                    check=False,
                    timeout=max_wait_s if max_wait_s > 0 else None,
                    capture_output=True,
                    text=True,
                )
            except subprocess.TimeoutExpired:
                rec = self.status(job_id)
                rec.error_message = f"bwait timed out after {max_wait_s}s"
                self.tracker.update(rec)
                return rec
            return self.status(job_id)

        # Poll fallback (bjobs)
        return self._poll_until_done(job_id, max_wait_s=max_wait_s, poll_s=poll_s)

    def wait_all(
        self,
        job_ids: Sequence[str],
        *,
        max_wait_s: float = 21600,
        poll_s: float = 20,
    ) -> list[JobRecord]:
        if not job_ids:
            return []
        if self.stub:
            return [self._stub_wait(j) for j in job_ids]

        if shutil.which("bwait") and len(job_ids) == 1:
            return [self.wait(job_ids[0], mode=WaitMode.BWAIT, max_wait_s=max_wait_s)]

        if shutil.which("bwait"):
            # ended(1) && ended(2) && ...
            expr = " && ".join(f"ended({j})" for j in job_ids)
            try:
                subprocess.run(
                    ["bwait", "-w", expr],
                    check=False,
                    timeout=max_wait_s if max_wait_s > 0 else None,
                    capture_output=True,
                    text=True,
                )
            except subprocess.TimeoutExpired:
                pass
            return [self.status(j) for j in job_ids]

        deadline = time.time() + max_wait_s
        results = {j: self.status(j) for j in job_ids}
        while time.time() < deadline:
            if all(
                r.status in (JobStatus.DONE, JobStatus.EXIT, JobStatus.NOT_FOUND)
                for r in results.values()
            ):
                break
            time.sleep(poll_s)
            results = {j: self.status(j) for j in job_ids}
        return list(results.values())

    # ------------------------------------------------------------------ status
    def status(self, job_id: str) -> JobRecord:
        existing = self.tracker.latest_by_job_id(job_id)
        base = existing or JobRecord(job_id=job_id, job_name="", queue="")

        if self.stub:
            # stub jobs complete immediately after "submit"
            if base.status in (JobStatus.PENDING, JobStatus.RUNNING):
                base.mark_finished(JobStatus.DONE, exit_code=0)
            return base

        try:
            proc = subprocess.run(
                ["bjobs", "-noheader", "-o", "jobid stat exit_code exec_host", job_id],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            base.status = JobStatus.UNKNOWN
            base.error_message = str(exc)
            return base

        line = (proc.stdout or "").strip()
        if proc.returncode != 0 or not line:
            # Job may have left bjobs history — try bhist briefly
            hist = self._bhist_exit(job_id)
            if hist is not None:
                base.mark_finished(
                    JobStatus.DONE if hist == 0 else JobStatus.EXIT,
                    exit_code=hist,
                )
                return base
            base.status = JobStatus.NOT_FOUND
            return base

        parts = line.split()
        # jobid stat exit_code exec_host
        if len(parts) >= 2:
            stat = parts[1].upper()
            base.status = self._map_status(stat)
            if len(parts) >= 3 and parts[2] not in ("-", ""):
                try:
                    base.exit_code = int(parts[2])
                except ValueError:
                    pass
            if len(parts) >= 4:
                base.exec_host = parts[3]
            if base.status in (JobStatus.DONE, JobStatus.EXIT):
                base.end_time = base.end_time or base.submit_time
        return base

    def kill(self, job_id: str) -> bool:
        if self.stub:
            rec = self.tracker.latest_by_job_id(job_id)
            if rec:
                rec.mark_finished(JobStatus.EXIT, exit_code=130, error_message="killed")
                self.tracker.update(rec)
            return True
        proc = subprocess.run(
            ["bkill", job_id], capture_output=True, text=True, check=False
        )
        return proc.returncode == 0

    # ----------------------------------------------------------------- helpers
    def _default_job_name(self, req: LsfSubmitRequest, queue_key: str) -> str:
        prefix = (self.cfg.get("defaults") or {}).get("job_name_prefix") or "zta"
        design = req.design_id or "job"
        short = uuid.uuid4().hex[:8]
        return f"{prefix}_{queue_key}_{design}_{short}"[:128]

    def _default_work_dir(self, req: LsfSubmitRequest, job_name: str) -> Path:
        root = log_root(self.cfg)
        wf = req.workflow_id or "adhoc"
        return root / wf / job_name

    def _log_paths(self, workflow_id: str, job_name: str) -> tuple[Path, Path, Path]:
        layout = self.cfg.get("log_layout") or {}
        root = log_root(self.cfg) / (workflow_id or "adhoc")
        root.mkdir(parents=True, exist_ok=True)
        # job_id unknown yet — use name; renamed conceptually via meta
        base = root / job_name
        stdout = Path(str(base) + (layout.get("stdout_suffix") or ".out"))
        stderr = Path(str(base) + (layout.get("stderr_suffix") or ".err"))
        meta = Path(str(base) + (layout.get("meta_suffix") or ".meta.json"))
        return stdout, stderr, meta

    def _prepare_script(self, req: LsfSubmitRequest, work_dir: Path) -> Path:
        if req.script_path:
            return Path(req.script_path)
        script = work_dir / "zta_job.sh"
        exports = "\n".join(
            f"export {shlex.quote(k)}={shlex.quote(v)}" for k, v in req.env.items()
        )
        body = f"""#!/bin/bash
set -euo pipefail
cd {shlex.quote(str(work_dir))}
{exports}
# ZTA LSF wrapper — Execution plane (0 tokens)
{req.command}
"""
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
        return script

    def _build_bsub_args(
        self,
        *,
        queue: dict,
        job_name: str,
        stdout: Path,
        stderr: Path,
        work_dir: Path,
        dependency: str,
        array_spec: str | None,
        extra: list[str],
    ) -> list[str]:
        args: list[str] = []
        bq = queue.get("bsub_queue")
        if bq:
            args.extend(["-q", str(bq)])
        # job name / array
        if array_spec:
            args.extend(["-J", f"{job_name}[{array_spec}]"])
        else:
            args.extend(["-J", job_name])
        args.extend(["-o", str(stdout), "-e", str(stderr)])
        args.extend(["-cwd", str(work_dir)])
        project = queue.get("project")
        if project:
            args.extend(["-P", str(project)])
        runtime = queue.get("runtime_limit_min")
        if runtime:
            # -W hours:minutes  or minutes depending on site; use minutes form
            args.extend(["-W", str(int(runtime))])
        slots = queue.get("slots")
        if slots:
            args.extend(["-n", str(int(slots))])
        res_req = queue.get("res_req") or ""
        license_res = queue.get("license_res") or ""
        # merge license into -R if present
        r_parts = [p for p in (res_req, license_res) if p]
        if r_parts:
            # if both are rusage-like, site admins should put license into res_req;
            # we pass the primary res_req; append license as extra -R only if distinct
            args.extend(["-R", str(res_req or license_res)])
            if res_req and license_res and license_res not in res_req:
                args.extend(["-R", str(license_res)])
        if dependency:
            args.extend(["-w", dependency])
        args.extend(extra)
        return args

    def _real_bsub(
        self,
        bsub_args: list[str],
        script: Path,
        work_dir: Path,
        env: dict[str, str],
    ) -> str:
        cmd = ["bsub", *bsub_args, str(script)]
        full_env = {**os.environ, **env}
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(work_dir),
            env=full_env,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            raise RuntimeError(f"bsub failed ({proc.returncode}): {out.strip()}")
        m = _JOB_ID_RE.search(out) or _ARRAY_ID_RE.search(out)
        if not m:
            raise RuntimeError(f"bsub succeeded but no job id parsed: {out.strip()}")
        return m.group(1)

    def _stub_submit(
        self, script: Path, work_dir: Path, stdout: Path, stderr: Path
    ) -> str:
        job_id = str(100000 + (uuid.uuid4().int % 900000))
        # Run command locally so demos produce real logs
        try:
            proc = subprocess.run(
                ["bash", str(script)],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(work_dir),
                timeout=120,
            )
            stdout.write_text(proc.stdout or "", encoding="utf-8")
            stderr.write_text(proc.stderr or "", encoding="utf-8")
            # encode exit in a marker for wait
            (work_dir / f".zta_stub_exit_{job_id}").write_text(
                str(proc.returncode), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            stderr.write_text(str(exc), encoding="utf-8")
            (work_dir / f".zta_stub_exit_{job_id}").write_text("1", encoding="utf-8")
        return job_id

    def _stub_wait(self, job_id: str) -> JobRecord:
        rec = self.tracker.latest_by_job_id(job_id) or JobRecord(
            job_id=job_id, job_name="stub", queue="stub"
        )
        exit_code = 0
        marker = Path(rec.work_dir) / f".zta_stub_exit_{job_id}" if rec.work_dir else None
        if marker and marker.exists():
            try:
                exit_code = int(marker.read_text(encoding="utf-8").strip())
            except ValueError:
                exit_code = 1
        rec.mark_finished(
            JobStatus.DONE if exit_code == 0 else JobStatus.EXIT,
            exit_code=exit_code,
        )
        if rec.work_dir:
            rec.secondary_logs = self.tracker.collect_secondary_logs(rec.work_dir)
        self.tracker.update(rec)
        return rec

    def _poll_until_done(
        self, job_id: str, *, max_wait_s: float, poll_s: float
    ) -> JobRecord:
        deadline = time.time() + max_wait_s
        last = self.status(job_id)
        while time.time() < deadline:
            if last.status in (JobStatus.DONE, JobStatus.EXIT, JobStatus.NOT_FOUND):
                return last
            time.sleep(poll_s)
            last = self.status(job_id)
        last.error_message = f"poll timed out after {max_wait_s}s"
        return last

    def _bhist_exit(self, job_id: str) -> int | None:
        if not shutil.which("bhist"):
            return None
        proc = subprocess.run(
            ["bhist", "-l", job_id],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        text = proc.stdout or ""
        m = re.search(r"Exited with exit code\s+(\d+)", text, re.I)
        if m:
            return int(m.group(1))
        if re.search(r"Done successfully", text, re.I):
            return 0
        return None

    @staticmethod
    def _map_status(stat: str) -> JobStatus:
        s = stat.upper()
        if s in ("PEND", "PSUSP", "WAIT"):
            return JobStatus.PENDING if s != "PSUSP" else JobStatus.SUSPENDED
        if s in ("RUN", "USUSP", "SSUSP"):
            return JobStatus.RUNNING if s == "RUN" else JobStatus.SUSPENDED
        if s == "DONE":
            return JobStatus.DONE
        if s in ("EXIT", "ZOMBI", "UNKNOWN"):
            return JobStatus.EXIT if s == "EXIT" else JobStatus.UNKNOWN
        return JobStatus.UNKNOWN
