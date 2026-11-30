from __future__ import annotations

import os
import re
import time
import shutil
import shlex
import sys
import uuid
from pathlib import Path

from .errors import CoclaError
from .observe_hook import EVENTS
from .storage import atomic_json, read_json


def prepare_observation(root: Path, cwd: Path) -> tuple[dict, Path]:
    record = {"instance": uuid.uuid4().hex, "session_id": str(uuid.uuid4())}
    directory = root / "claude-observations" / record["instance"]
    atomic_json(directory / "config.json", {**record, "cwd": str(cwd)})
    script = directory / "observe-hook-v1.py"
    shutil.copyfile(Path(__file__).with_name("observe_hook.py"), script)
    interpreter = shutil.which("python3", path=os.defpath) or sys.executable
    argv = [interpreter, "-I", str(script), str(directory)]
    command = shlex.join(argv) + " >/dev/null 2>&1 || true"
    settings = directory / "settings.json"
    config = {"hooks": {
        name: [{"hooks": [{"type": "command", "command": command, "timeout": 2}]}]
        for name in sorted(EVENTS)
    }}
    if status_line := os.environ.get("HERDR_COCLA_STATUSLINE_COMMAND"):
        config["statusLine"] = {"type": "command", "command": shlex.join([*argv, status_line]) + " 2>/dev/null"}
    atomic_json(settings, config)
    return record, settings


def read_observation(root: Path, registration: dict) -> dict:
    record = registration.get("observation")
    if not isinstance(record, dict):
        return {"state": "unconfigured"}
    instance, session = record.get("instance"), record.get("session_id")
    if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance) or not isinstance(session, str):
        return {"state": "unavailable"}
    directory = root / "claude-observations" / instance

    def event(path: Path, *, accept_current: bool = False) -> dict | None:
        try:
            value = read_json(path, max_bytes=4096, restrict_permissions=False)
            if value.get("instance") == instance and (value.get("session_id") == session or accept_current):
                if isinstance(value.get("observed_at_ns"), int):
                    return value
        except (CoclaError, OSError, ValueError, RecursionError):
            pass
        return None

    started = event(directory / "SessionStart.json", accept_current=True)
    if started is None:
        return {"state": "unavailable", "session_id": session}
    session = started["session_id"]
    end = event(directory / "SessionEnd.json")
    if end and end["observed_at_ns"] >= started["observed_at_ns"]:
        return {"state": "ended", "session_id": session, "last_event": end}
    relevant = [started]
    for name in EVENTS - {"SessionStart", "SessionEnd", "UserPromptSubmit"}:
        if captured := event(directory / f"{name}.json"):
            relevant.append(captured)
    try:
        if latest := max(directory.glob("UserPromptSubmit-*.json"), key=lambda path: path.stat().st_mtime_ns, default=None):
            if captured := event(latest):
                relevant.append(captured)
    except OSError:
        pass
    result = {"state": "observed", "session_id": session,
              "last_event": max(relevant, key=lambda item: item["observed_at_ns"])}
    result["stale"] = time.time_ns() - result["last_event"]["observed_at_ns"] > 300_000_000_000
    if snapshot := event(directory / "StatusLine.json"):
        snapshot["stale"] = time.time_ns() - snapshot["observed_at_ns"] > 300_000_000_000
        result["status_line"] = snapshot
    return result


def input_observed(root: Path, request: dict) -> bool:
    instance = request.get("claude_instance")
    if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
        return False
    attempts = [*request.get("prior_submission_attempts", []), request.get("submission_attempt") or {}]
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        attempt_id = attempt.get("id")
        if not isinstance(attempt_id, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt_id):
            continue
        try:
            event = read_json(root / "claude-observations" / instance / f"UserPromptSubmit-{attempt_id}.json",
                              max_bytes=4096, restrict_permissions=False)
        except (CoclaError, OSError, ValueError, RecursionError):
            continue
        if (event.get("instance"), event.get("attempt_id"), event.get("job_id"), event.get("event")) == (
            instance, attempt_id, request.get("job_id"), "UserPromptSubmit"
        ):
            return True
    return False
