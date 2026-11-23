from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Config
from .errors import CoclaError
from .hc import HcClient
from .storage import atomic_json, ensure_private_dir, read_json, terminal_lock, utc_now

PROTOCOL_VERSION = 1
MODES = {"consult", "review", "investigate"}
STATUSES = {"completed", "needs_input", "blocked", "failed", "cancelled"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TERMINAL_RE = re.compile(r"^t[a-z0-9]+$")


def _uuid7() -> str:
    """Generate an RFC 9562 UUIDv7 without requiring Python 3.14."""
    timestamp_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    random_bits = int.from_bytes(os.urandom(10), "big")
    value = timestamp_ms << 80
    value |= 0x7 << 76
    value |= (random_bits & ((1 << 76) - 1))
    value &= ~(0b11 << 62)
    value |= 0b10 << 62
    return str(uuid.UUID(int=value))


class CoclaService:
    def __init__(self, root: Path, config: Config, hc: HcClient | None = None):
        self.root = ensure_private_dir(root)
        self.config = config
        self.hc = hc or HcClient(config.hc_command)
        self.jobs = ensure_private_dir(root / "jobs")
        self.sessions_file = root / "sessions.json"

    def _sessions(self) -> dict[str, dict]:
        if not self.sessions_file.exists():
            return {}
        value = read_json(self.sessions_file)
        sessions = value.get("sessions", {})
        return sessions if isinstance(sessions, dict) else {}

    def _save_sessions(self, sessions: dict[str, dict]) -> None:
        atomic_json(self.sessions_file, {"version": 1, "sessions": sessions})

    def start_session(self, name: str, cwd: Path) -> dict:
        with terminal_lock(self.root, "session_registry", wait_seconds=60):
            return self._start_session_locked(name, cwd)

    def _start_session_locked(self, name: str, cwd: Path) -> dict:
        if not NAME_RE.fullmatch(name):
            raise CoclaError("invalid_name", "session name must match [a-z0-9][a-z0-9_-]{0,31}")
        cwd = cwd.expanduser().resolve(strict=True)
        if not cwd.is_dir():
            raise CoclaError("invalid_cwd", "session cwd must be a directory")
        sessions = self._sessions()
        if name in sessions:
            try:
                current = self.hc.get(sessions[name]["terminal"])
                if current.get("state") != "finished":
                    raise CoclaError("session_exists", f"session already exists: {name}")
            except CoclaError as exc:
                if exc.code == "session_exists":
                    raise
        started = self.hc.start(name, cwd, self.config.claude_command)
        terminal = started.get("address") or started.get("terminal")
        if not terminal:
            raise CoclaError("hc_invalid_response", "hc run did not return a terminal address")
        record = {
            "name": name,
            "terminal": terminal,
            "cwd": str(cwd),
            "created_at": utc_now(),
            "jobs_completed": 0,
            "completed_jobs": [],
        }
        sessions[name] = record
        self._save_sessions(sessions)
        return record

    def list_sessions(self) -> list[dict]:
        result = []
        for record in self._sessions().values():
            item = dict(record)
            try:
                current = self.hc.get(record["terminal"])
                item.update({"state": current.get("state"), "status": current.get("status"), "turn": current.get("turn")})
            except CoclaError as exc:
                item["error"] = exc.code
            result.append(item)
        return sorted(result, key=lambda item: item["name"])

    def session(self, name: str) -> dict:
        record = self._sessions().get(name)
        if not record:
            raise CoclaError("session_not_found", f"unknown session: {name}")
        return record

    def session_status(self, name: str) -> dict:
        record = self.session(name)
        return {**record, "terminal_state": self.hc.get(record["terminal"])}

    def attach(self, name: str) -> None:
        self.hc.attach(self.session(name)["terminal"])

    def _job_dir(self, job_id: str) -> Path:
        try:
            canonical = str(uuid.UUID(job_id))
        except ValueError as exc:
            raise CoclaError("invalid_job_id", "job ID must be a UUID") from exc
        return self.jobs / canonical

    def _core_generation(self) -> dict:
        status = self.hc.server_status()
        core = status.get("core") if isinstance(status.get("core"), dict) else {}
        holder = status.get("holder") if isinstance(status.get("holder"), dict) else {}
        return {
            "pid": status.get("pid"),
            "core_id": core.get("id"),
            "holder_pid": holder.get("pid"),
            "holder_instance": holder.get("instance"),
        }

    def _check_session_budget(self, session: dict) -> None:
        try:
            created = datetime.fromisoformat(session["created_at"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError) as exc:
            raise CoclaError("invalid_session", "session has an invalid created_at timestamp") from exc
        age = datetime.now(timezone.utc) - created
        if int(session.get("jobs_completed", 0)) >= self.config.max_session_jobs:
            raise CoclaError("recycle_required", "session reached max_session_jobs")
        if age > timedelta(hours=self.config.max_session_age_hours):
            raise CoclaError("recycle_required", "session reached max_session_age_hours")

    def _record_completed_job(self, name: str, job_id: str) -> None:
        with terminal_lock(self.root, "session_registry", wait_seconds=60):
            sessions = self._sessions()
            if name in sessions:
                completed = sessions[name].setdefault("completed_jobs", [])
                if job_id in completed:
                    return
                completed.append(job_id)
                sessions[name]["jobs_completed"] = int(sessions[name].get("jobs_completed", 0)) + 1
                self._save_sessions(sessions)

    def _prompt(self, request: dict) -> str:
        result_path = request["result_path"]
        return f"""HERDR-COCLA DELEGATED JOB
Protocol: {PROTOCOL_VERSION}
Job ID: {request['job_id']}
Mode: {request['mode']}
Policy: read-only; do not modify project files or run destructive commands.

Task:
{request['task']}

Work normally in this interactive Claude Code session and keep your normal answer visible.
Before finishing the turn, write the final machine-readable result to:
{result_path}

Write a temporary file in the same directory and atomically rename it to result.json.
The JSON object must contain exactly this common contract (additional fields are allowed):
{{
  "protocol_version": 1,
  "job_id": "{request['job_id']}",
  "status": "completed|needs_input|blocked|failed|cancelled",
  "completed_at": "RFC3339 timestamp",
  "summary": "concise final answer",
  "findings": [],
  "questions": [],
  "files_changed": [],
  "verification": [],
  "error": null
}}
Do not include credentials, hidden reasoning, or OAuth/session data. Writing result.json is part of this task.
{self._notification_instruction(request)}
"""

    @staticmethod
    def _notification_instruction(request: dict) -> str:
        callback = request.get("callback_terminal")
        if not callback:
            return ""
        return (
            "After the atomic rename, send this bounded notification (no answer body):\n"
            f"hc send {callback} \"HERDR_COCLA_RESULT v=1 job={request['job_id']} status=<status>\""
        )

    def _validate_result(self, value: dict, job_id: str) -> dict:
        if value.get("protocol_version") != PROTOCOL_VERSION:
            raise CoclaError("invalid_result", "unsupported result protocol_version")
        if value.get("job_id") != job_id:
            raise CoclaError("invalid_result", "result job_id does not match request")
        if value.get("status") not in STATUSES:
            raise CoclaError("invalid_result", "result has an unknown status")
        for key in ("summary",):
            if not isinstance(value.get(key), str):
                raise CoclaError("invalid_result", f"result {key} must be a string")
        for key in ("findings", "questions", "files_changed", "verification"):
            if not isinstance(value.get(key), list):
                raise CoclaError("invalid_result", f"result {key} must be an array")
        return value

    def _read_result(self, job_id: str) -> dict:
        value = read_json(self._job_dir(job_id) / "result.json", max_bytes=self.config.max_result_bytes)
        return self._validate_result(value, job_id)

    def delegate(
        self,
        session_name: str,
        mode: str,
        task: str,
        *,
        wait_lock: float = 0,
        callback_terminal: str | None = None,
    ) -> dict:
        if mode not in MODES:
            raise CoclaError("invalid_mode", f"mode must be one of: {', '.join(sorted(MODES))}")
        if not task.strip() or len(task) > 100_000:
            raise CoclaError("invalid_task", "task must contain 1 to 100000 characters")
        session = self.session(session_name)
        self._check_session_budget(session)
        terminal = session["terminal"]
        if callback_terminal:
            if not TERMINAL_RE.fullmatch(callback_terminal):
                raise CoclaError("invalid_callback", "callback terminal address is invalid")
            callback_state = self.hc.get(callback_terminal)
            if callback_state.get("state") == "finished":
                raise CoclaError("invalid_callback", "callback terminal is not live")
        job_id = _uuid7()
        job_dir = ensure_private_dir(self.jobs / job_id)
        request = {
            "protocol_version": PROTOCOL_VERSION,
            "job_id": job_id,
            "created_at": utc_now(),
            "mode": mode,
            "working_directory": session["cwd"],
            "permission": "read_only",
            "task": task,
            "session": session_name,
            "terminal": terminal,
            "result_path": str(job_dir / "result.json"),
            "state": "created",
        }
        if callback_terminal:
            request["callback_terminal"] = callback_terminal
        atomic_json(job_dir / "request.json", request)

        with terminal_lock(self.root, terminal, wait_seconds=wait_lock):
            terminal_state = self.hc.get(terminal)
            semantic = terminal_state.get("status")
            semantic_state = semantic.get("state") if isinstance(semantic, dict) else semantic
            if semantic_state not in {"idle", "done"}:
                request["state"] = "agent_status_unavailable" if not semantic_state else "not_ready"
                atomic_json(job_dir / "request.json", request)
                raise CoclaError(
                    request["state"],
                    f"Claude terminal must report idle or done, got {semantic_state or 'unknown'}",
                    details={"job_id": job_id, "terminal": terminal},
                )
            request["turn_before"] = terminal_state.get("turn")
            request["core_generation"] = self._core_generation()
            request["state"] = "running"
            atomic_json(job_dir / "request.json", request)
            self.hc.send_wait(terminal, self._prompt(request), self.config.send_timeout_seconds)
            cancel_path = job_dir / "cancel-requested.json"
            if cancel_path.exists():
                request["state"] = "cancelled"
                request["cancelled_at"] = utc_now()
                atomic_json(job_dir / "request.json", request)
                return {"ok": True, "job_id": job_id, "cancelled": True}
            try:
                result = self._read_result(job_id)
            except CoclaError as first:
                if not self.config.repair_invalid_result or first.code not in {"not_found", "invalid_json", "invalid_result"}:
                    request["state"] = "protocol_incomplete"
                    atomic_json(job_dir / "request.json", request)
                    raise CoclaError("protocol_incomplete", first.message, details={"job_id": job_id}) from first
                repair = (
                    f"HERDR-COCLA repair for job {job_id}: the required result artifact is missing or invalid "
                    f"({first.message}). Do not redo the task. Write a valid result.json now at {request['result_path']}."
                )
                self.hc.send_wait(terminal, repair, min(self.config.send_timeout_seconds, 120))
                try:
                    result = self._read_result(job_id)
                except CoclaError as second:
                    request["state"] = "protocol_incomplete"
                    atomic_json(job_dir / "request.json", request)
                    raise CoclaError("protocol_incomplete", second.message, details={"job_id": job_id}) from second
            request["state"] = "finished"
            request["completed_at"] = utc_now()
            request["session_accounted"] = False
            atomic_json(job_dir / "request.json", request)
            response = {"ok": True, "job_id": job_id, "result": result}
            try:
                self._record_completed_job(session_name, job_id)
                request["session_accounted"] = True
                atomic_json(job_dir / "request.json", request)
            except (CoclaError, OSError) as exc:
                response["warnings"] = [
                    {
                        "code": "session_accounting_deferred",
                        "message": str(exc),
                    }
                ]
            return response

    def get_job(self, job_id: str) -> dict:
        directory = self._job_dir(job_id)
        request = read_json(directory / "request.json")
        result = None
        if (directory / "result.json").exists():
            result = self._read_result(job_id)
        return {"ok": True, "job_id": job_id, "request": request, "result": result}

    def wait_job(self, job_id: str, timeout: int = 300) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                result = self._read_result(job_id)
                return {"ok": True, "job_id": job_id, "result": result}
            except CoclaError as exc:
                if exc.code != "not_found":
                    raise
            time.sleep(0.25)
        raise CoclaError("job_timeout", f"job did not produce a result within {timeout}s")

    def cancel_job(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if job["result"] is not None or job["request"].get("state") == "finished":
            return {"ok": True, "job_id": job_id, "already_completed": True}
        terminal = job["request"].get("terminal")
        atomic_json(
            self._job_dir(job_id) / "cancel-requested.json",
            {"job_id": job_id, "requested_at": utc_now()},
        )
        outcome = self.hc.interrupt(terminal) if terminal else {}
        try:
            with terminal_lock(self.root, terminal, wait_seconds=0):
                current = read_json(self._job_dir(job_id) / "request.json")
                if not (self._job_dir(job_id) / "result.json").exists():
                    current["state"] = "cancelled"
                    current["cancelled_at"] = utc_now()
                    atomic_json(self._job_dir(job_id) / "request.json", current)
        except CoclaError as exc:
            if exc.code != "session_busy":
                raise
        return {"ok": True, "job_id": job_id, "cancel_requested": True, "interrupt": outcome}

    def _recover_one(self, directory: Path, current_generation: dict) -> dict:
        request = read_json(directory / "request.json")
        state = request.get("state")
        if state in {"finished", "cancelled", "protocol_incomplete", "interrupted_unknown"}:
            if (
                state == "finished"
                and request.get("session_accounted", True) is False
                and request.get("session")
            ):
                self._record_completed_job(request["session"], request["job_id"])
                request["session_accounted"] = True
                atomic_json(directory / "request.json", request)
                return {"job_id": request.get("job_id"), "state": state, "changed": True}
            return {"job_id": request.get("job_id"), "state": state, "changed": False}
        try:
            result = self._read_result(request["job_id"])
        except CoclaError as exc:
            if exc.code != "not_found":
                request["state"] = "protocol_incomplete"
            elif request.get("core_generation") != current_generation:
                request["state"] = "interrupted_unknown"
            else:
                try:
                    terminal_state = self.hc.get(request["terminal"])
                    semantic = terminal_state.get("status")
                    semantic_state = semantic.get("state") if isinstance(semantic, dict) else semantic
                except CoclaError:
                    semantic_state = None
                request["state"] = "recovered_waiting" if semantic_state == "working" else "protocol_incomplete"
            request["recovered_at"] = utc_now()
            atomic_json(directory / "request.json", request)
            return {"job_id": request.get("job_id"), "state": request["state"], "changed": True}
        request["state"] = "finished"
        request["completed_at"] = result.get("completed_at", utc_now())
        atomic_json(directory / "request.json", request)
        return {"job_id": request.get("job_id"), "state": "finished", "changed": True}

    def recover_jobs(self, job_id: str | None = None) -> dict:
        directories = [self._job_dir(job_id)] if job_id else sorted(self.jobs.iterdir())
        if job_id and not (directories[0] / "request.json").exists():
            raise CoclaError("not_found", f"unknown job: {job_id}")
        recovered = []
        current_generation = self._core_generation()
        for directory in directories:
            if not directory.is_dir() or not (directory / "request.json").exists():
                continue
            snapshot = read_json(directory / "request.json")
            terminal = snapshot.get("terminal")
            if not terminal:
                recovered.append({"job_id": snapshot.get("job_id"), "state": "invalid_request", "changed": False})
                continue
            try:
                with terminal_lock(self.root, terminal, wait_seconds=0):
                    recovered.append(self._recover_one(directory, current_generation))
            except CoclaError as exc:
                if exc.code != "session_busy":
                    raise
                recovered.append({"job_id": snapshot.get("job_id"), "state": snapshot.get("state"), "changed": False, "active": True})
        return {"ok": True, "jobs": recovered}

    def cleanup(self) -> dict:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.config.retention_days)
        removed = []
        for directory in self.jobs.iterdir():
            if not directory.is_dir():
                continue
            modified = datetime.fromtimestamp(directory.stat().st_mtime, timezone.utc)
            if modified < cutoff:
                shutil.rmtree(directory)
                removed.append(directory.name)
        return {"ok": True, "removed": removed}


ROUTING_ENV_NAMES = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
}


def doctor(config: Config, hc: HcClient | None = None) -> dict:
    hc = hc or HcClient(config.hc_command)
    checks = []
    ok = True
    try:
        hc_path = shutil.which(config.hc_command)
        checks.append({"name": "hc", "ok": True, "detail": f"{hc_path or config.hc_command} ({hc.version()})"})
    except CoclaError as exc:
        checks.append({"name": "hc", "ok": False, "detail": exc.message})
        ok = False
    executable = shutil.which(config.claude_command)
    if executable:
        try:
            completed = subprocess.run([executable, "--version"], text=True, capture_output=True, timeout=10)
            detail = f"{executable} ({(completed.stdout or completed.stderr).strip()})"
            checks.append({"name": "claude", "ok": completed.returncode == 0, "detail": detail})
            ok = ok and completed.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks.append({"name": "claude", "ok": False, "detail": str(exc)})
            ok = False
    else:
        checks.append({"name": "claude", "ok": False, "detail": "not found"})
        ok = False
    present = sorted(name for name in ROUTING_ENV_NAMES if os.environ.get(name))
    checks.append(
        {
            "name": "billing_routing_environment",
            "ok": not present,
            "detail": "none" if not present else "set: " + ", ".join(present),
            "warning": bool(present),
        }
    )
    if os.name == "nt":
        shell = shutil.which("sh")
        checks.append(
            {
                "name": "windows_sh",
                "ok": bool(shell),
                "detail": shell or "not found; required only by hc templates or quoted-command features",
                "warning": not bool(shell),
            }
        )
    return {
        "ok": ok and not present,
        "checks": checks,
        "notice": "Verify subscription authentication and allowance inside interactive Claude Code with /status and /usage. Billing behavior is controlled by Anthropic, not herdr-cocla.",
    }

