"""Claude Code command hook. This script runs directly in an isolated interpreter."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

EVENTS = {"SessionStart", "SessionEnd", "UserPromptSubmit", "PermissionRequest", "Notification", "StopFailure", "Stop"}
NOTIFICATIONS = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "idle_prompt",
                 "auth_success", "quota_auto_resume_fired", "quota_auto_resume_stale", "quota_auto_resume_disabled"}
ERRORS = {"rate_limit", "authentication_failed", "oauth_org_not_allowed", "account_on_hold", "billing_error",
          "invalid_request", "model_not_found", "server_error", "max_output_tokens", "cloud_credential_error"}
HEADER = re.compile(
    r'\A[ \t\r\n]{0,8}(?:<pasted_content id="[0-9a-zA-Z_-]{1,64}">\n)?'
    r'(?:<hc from="[a-zA-Z0-9_./-]{1,128}">)?'
    r'HERDR-COCLA (DELEGATED JOB|RESULT REPAIR)\nProtocol: 1\nJob ID: ([0-9a-f-]{36})\nAttempt ID: ([0-9a-f]{32})\n'
)


def active_session(directory: Path, config: dict) -> str:
    try:
        start = json.loads((directory / "SessionStart.json").read_text(encoding="utf-8"))
        if start.get("instance") == config["instance"]:
            return start["session_id"]
    except FileNotFoundError:
        pass
    return config["session_id"]


def capture(directory: Path, payload: dict) -> None:
    config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    event = payload.get("hook_event_name")
    session = payload.get("session_id")
    if event not in EVENTS or not isinstance(session, str):
        return
    if str(uuid.UUID(session)) != session:
        return
    active = active_session(directory, config)
    if session != active and not (event == "SessionStart" and payload.get("source") in {"clear", "resume"}):
        return
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or str(Path(cwd).resolve()) != config["cwd"]:
        return
    record = {"source": "claude_hook", "event": event, "session_id": session,
              "instance": config["instance"], "observed_at_ns": time.time_ns()}
    if event == "UserPromptSubmit":
        prompt = payload.get("prompt")
        match = HEADER.match(prompt) if isinstance(prompt, str) else None
        if not match:
            return
        kind, job_id, attempt_id = match.groups()
        job = directory.parent.parent / "jobs" / job_id / "request.json"
        request = json.loads(job.read_text(encoding="utf-8"))
        attempts = [*request.get("prior_submission_attempts", []), request.get("submission_attempt") or {}]
        if (request.get("job_id"), request.get("claude_instance")) != (job_id, config["instance"]):
            return
        if not any(attempt.get("id") == attempt_id and attempt.get("kind") == kind for attempt in attempts):
            return
        record.update(job_id=job_id, attempt_id=attempt_id, attempt_kind=kind)
    if event == "StopFailure":
        reason = payload.get("error")
        record["reason"] = reason if reason in ERRORS else "unknown"
    if event == "Notification":
        kind = payload.get("notification_type")
        record["reason"] = kind if kind in NOTIFICATIONS else "unknown"
    name = f"{event}-{record['attempt_id']}" if event == "UserPromptSubmit" else event
    publish(directory, name, record)


def publish(directory: Path, name: str, record: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(record, handle)
            handle.flush()
            os.replace(temporary, directory / f"{name}.json")
        finally:
            temporary.unlink(missing_ok=True)


def capture_status_line(directory: Path, payload: dict) -> None:
    config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    session = active_session(directory, config)
    if payload.get("session_id") != session:
        return
    fields = {"model": ("id", "display_name"), "context_window": ("used_percentage",)}
    record = {"source": "claude_statusline", "instance": config["instance"], "session_id": session,
              "observed_at_ns": time.time_ns()}
    for name, keys in fields.items():
        source = payload.get(name)
        if isinstance(source, dict):
            record[name] = {key: source[key] for key in keys if type(source.get(key)) in (int, float, str)}
    limits = payload.get("rate_limits")
    if isinstance(limits, dict):
        record["rate_limits"] = {}
        for window in ("five_hour", "seven_day"):
            values = limits.get(window)
            if isinstance(values, dict):
                record["rate_limits"][window] = {
                    key: values[key] for key in ("used_percentage", "resets_at") if type(values.get(key)) in (int, float)
                }
    publish(directory, "StatusLine", record)


if __name__ == "__main__":
    # Hook failures and diagnostics must never become conversation content.
    try:
        directory = Path(sys.argv[1])
        raw = sys.stdin.buffer.read(2_000_000)
        if len(sys.argv) == 3:
            try:
                capture_status_line(directory, json.loads(raw))
            finally:
                subprocess.run(sys.argv[2], shell=True, input=raw, stderr=subprocess.DEVNULL, timeout=2, check=False)
        else:
            capture(directory, json.loads(raw))
    except Exception:
        pass
