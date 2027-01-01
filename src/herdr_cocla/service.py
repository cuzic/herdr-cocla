from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import time
import tomllib
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .agents import AGENTS, agent as agent_spec
from .config import Config
from . import gitguard
from .errors import CoclaError
from .hc import HcClient, TERMINAL_RE
from .observation import input_observed, prepare_observation
from .storage import atomic_json, ensure_private_dir, read_json, terminal_lock, utc_now

PROTOCOL_VERSION = 1
MODES = {"consult", "review", "investigate", "implement"}
POLICIES = {
    "read_only": "Policy: read-only; do not modify project files or run destructive commands.",
    "worktree_write": (
        "Policy: implement. You may edit files inside {cwd} and run builds and tests there.\n"
        "Do not change Git state: no git add, commit, stash, reset, restore --staged, checkout or switch\n"
        "of branches, merge, rebase, cherry-pick, pull, fetch, push, tag, or branch; and do not create or\n"
        "update pull requests. Leave every change uncommitted in the worktree; the requester reviews the\n"
        "diff and commits. herdr-cocla checks HEAD, the branch, its upstream and the index afterwards and\n"
        "fails the job if any of them changed. Do not edit files outside {cwd} except the result file.\n"
        "Record each build or test command you ran in \"verification\" as\n"
        "{{\"command\": \"...\", \"exit_code\": 0, \"ok\": true, \"summary\": \"...\"}}, and the files you\n"
        "changed in \"files_changed\".\n"
        "Run every requested build and test to completion. If a command moves to the background, wait for it\n"
        "to finish before writing the result; herdr-cocla keeps waiting after your turn ends. Write the\n"
        "result file only when all requested work is done, then stop: do not continue working after it."
    ),
}
STATUSES = {"completed", "needs_input", "blocked", "failed", "cancelled"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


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


def _codex_sandbox(args: list[str]) -> str | None:
    for index, arg in enumerate(args):
        if arg in {"-s", "--sandbox"} and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--sandbox="):
            return arg.split("=", 1)[1]
    return None


def _toml_value(value) -> str | None:
    # Scalars only: arrays, dates and nested tables are dropped for that run (Codex's project
    # entries hold only trust_level today).
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)  # TOML refuses \ud83d-style surrogate escapes
    return None


def _codex_trust(cwd: Path, config: Path | None = None) -> str | None:
    """`projects=...` trusting CWD and its main checkout for this run only (Codex resolves a
    worktree's trust to the repository root); nothing is written to the owner's config. The
    override replaces the whole table for that run: the owner's entries for these directories
    and their parents are carried over, and one marked anything but trusted means no override
    at all (None)."""
    dirs = [Path(cwd).resolve()]
    try:
        dirs.append(gitguard.main_checkout(Path(cwd)))
    except CoclaError:
        pass  # not a git checkout: the directory itself is enough
    path = config or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        projects = tomllib.loads(path.read_text(encoding="utf-8")).get("projects", {})
    except FileNotFoundError:
        projects = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None  # cannot see the owner's choices: do not override them
    if not isinstance(projects, dict):
        return None
    # Only entries for these directories or their parents can bear on this run; the rest would
    # only grow one argument toward Linux's 128 KiB limit. Keys are compared resolved, so an
    # entry written through a symlink still counts.
    ancestors = {a for d in dirs for a in (d, *d.parents)}
    tables = {}
    for key, value in projects.items():
        if isinstance(value, dict) and Path(key).expanduser().resolve() in ancestors:
            if value.get("trust_level", "trusted") != "trusted":
                return None
            tables[key] = dict(value)
    for d in dict.fromkeys(str(d) for d in dirs):
        tables.setdefault(d, {})["trust_level"] = "trusted"
    entries = []
    for key, value in tables.items():
        fields = [f"{name}={v}" for name, raw in value.items() if (v := _toml_value(raw)) is not None]
        entries.append(f"{json.dumps(key, ensure_ascii=False)}={{{', '.join(fields)}}}")
    return f"projects={{{', '.join(entries)}}}"


def _names_projects(arg: str) -> bool:
    """Whether ARG sets Codex's projects table: projects=..., -cprojects=..., --config=projects=..."""
    for prefix in ("--config=", "-c"):
        if arg.startswith(prefix):
            return arg.removeprefix(prefix).startswith("projects")
    return arg.startswith("projects")


# Startup dialogs for hooks that are new or changed since the owner approved them, by agent.
HOOK_DIALOGS = {
    "muse": ("Review plugin hooks", "Continue without trusting"),
    "codex": ("Hooks need review", "Continue without trusting"),
}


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

    def start_session(
        self, name: str, cwd: Path, *, model: str | None = None, reuse_existing: bool = False, observe: bool = False,
        agent: str = "claude",
    ) -> dict:
        spec = agent_spec(agent)
        try:  # each new worker also ends the ones left in removed worktrees
            self.stop_orphaned_sessions()
        except (CoclaError, OSError):
            pass
        with terminal_lock(self.root, "session_registry", wait_seconds=60):
            return self._start_session_locked(
                name, cwd, model=model, reuse_existing=reuse_existing, observe=observe and spec.observable, agent=spec.name,
            )

    def _start_session_locked(
        self, name: str, cwd: Path, *, model: str | None, reuse_existing: bool, observe: bool, agent: str,
    ) -> dict:
        if not NAME_RE.fullmatch(name):
            raise CoclaError("invalid_name", "session name must match [a-z0-9][a-z0-9_-]{0,31}")
        cwd = cwd.expanduser().resolve(strict=True)
        if not cwd.is_dir():
            raise CoclaError("invalid_cwd", "session cwd must be a directory")
        sessions = self._sessions()
        existing = sessions.get(name)
        if existing is not None:
            if reuse_existing and Path(existing["cwd"]).resolve() != cwd:
                raise CoclaError("session_cwd_mismatch", "registered session belongs to a different repository")
            if reuse_existing and existing.get("agent", "claude") != agent:
                raise CoclaError("session_agent_mismatch", f"registered session {name} runs a different agent")
            try:
                current = self.hc.get(existing["terminal"])
            except CoclaError as exc:
                if reuse_existing and exc.details.get("hc_kind") != "not_found":
                    raise
            else:
                if current.get("state") != "finished":
                    if reuse_existing:
                        return existing
                    raise CoclaError("session_exists", f"session already exists: {name}")
        observation = None
        spec = AGENTS[agent]
        command = getattr(self.config, spec.command_key)
        if agent != "claude":
            # Herdr's core may not share this shell's PATH (for example pnpm or npm global bins),
            # and Node-based agents also need their interpreter on PATH.
            executable = shutil.which(command)
            env = shutil.which("env", path=os.defpath)
            if executable is None:
                raise CoclaError(f"{agent}_not_found", f"{command} was not found on PATH")
            if env is not None:
                command = [env, f"PATH={os.environ.get('PATH', os.defpath)}", os.path.abspath(executable)]
        extra_args = list(getattr(self.config, spec.worker_args_key)) if spec.worker_args_key else []
        if spec.writable_dir_flag:
            # The worker writes result.json under the private jobs directory, outside its workspace.
            # Codex ignores extra writable roots (and exits) under its read-only sandbox.
            sandbox = _codex_sandbox(extra_args)
            if sandbox == "read-only":
                raise CoclaError("invalid_worker_args", "a Codex worker cannot write its result under --sandbox read-only")
            if sandbox is None:
                extra_args.extend(["--sandbox", "workspace-write"])
            extra_args.extend([spec.writable_dir_flag, str(self.jobs)])
        extra_args.extend(arg for arg in spec.trust_args if arg not in extra_args)
        if spec.trust_by_config and not any(_names_projects(arg) for arg in extra_args):
            if trust := _codex_trust(cwd):
                extra_args.extend(["-c", trust])
        if spec.quiet_args and not any(spec.quiet_args[-1].split("=")[0] in arg for arg in extra_args):
            extra_args.extend(spec.quiet_args)
        if observe:
            observation, settings = prepare_observation(self.root, cwd)
            started = self.hc.start(
                name, cwd, command, model=model,
                session_id=observation["session_id"], settings=settings,
            )
        elif extra_args:
            started = self.hc.start(name, cwd, command, model=model, extra_args=extra_args)
        else:
            started = self.hc.start(name, cwd, command, model=model)
        terminal = started.get("address") or started.get("terminal")
        if not terminal:
            raise CoclaError("hc_invalid_response", "hc run did not return a terminal address")
        record = {
            "name": name,
            "agent": agent,
            "terminal": terminal,
            "cwd": str(cwd),
            "created_at": utc_now(),
            "jobs_completed": 0,
            "completed_jobs": [],
        }
        if observation is not None:
            record["observation"] = observation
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

    def forget_session(self, name: str, *, terminal: str | None = None) -> bool:
        """Drop NAME's registration; with TERMINAL, only while NAME still runs that terminal."""
        with terminal_lock(self.root, "session_registry", wait_seconds=60):
            sessions = self._sessions()
            if terminal is not None and (sessions.get(name) or {}).get("terminal") != terminal:
                return False
            found = sessions.pop(name, None) is not None
            if found:
                self._save_sessions(sessions)
            return found

    def stop_session(self, name: str, *, orphan_terminal: str | None = None) -> dict:
        """End a session's worker and forget it; refused while it works or a job may still finish.

        With ORPHAN_TERMINAL (the sweep), only that terminal, and only while its directory is gone.
        """
        record = self.session(name)
        terminal = record["terminal"]
        if orphan_terminal is not None and terminal != orphan_terminal:
            raise CoclaError("session_changed", f"session {name} now runs another worker")
        if orphan_terminal is None and self._broker_serves(name):
            raise CoclaError("broker_session", f"a review queue serves session {name}; stop it with"
                             " herdr-cocla stop REPO TARGET")
        with terminal_lock(self.root, terminal, wait_seconds=0):
            if orphan_terminal is not None and Path(record["cwd"]).exists():
                raise CoclaError("session_changed", f"the directory of session {name} is back")
            if self._worker_state(terminal) == "working":
                raise CoclaError("session_busy", f"session {name} is working; wait for its job or cancel it first")
            if orphan_terminal is None and (pending := self._pending_jobs(name, terminal)):
                raise CoclaError("session_busy", f"job {pending[0]} of session {name} may still finish; check it with"
                                 f" herdr-cocla job recover {pending[0]}, or give it up with herdr-cocla job cancel"
                                 f" {pending[0]}", details={"jobs": pending})
            from .review import _end_leftovers, _worker_processes  # Muse's session host outlives hc kill

            processes = _worker_processes(self.hc, terminal)
            try:
                self.hc.kill(terminal)
            except CoclaError as exc:
                if exc.details.get("hc_kind") not in {"not_found", "finished"}:
                    raise
            leftovers = _end_leftovers(processes)
            self.forget_session(name, terminal=terminal)
        reply = {"ok": True, "stopped": name, "terminal": terminal}
        if leftovers:
            reply["leftover_processes_ended"] = leftovers
        return reply

    @staticmethod
    def _broker_serves(name: str) -> bool:
        """A review queue under ~/herdr-cocla-reviews whose broker has not stopped serves session NAME."""
        try:
            binding = read_json(Path.home() / "herdr-cocla-reviews" / name / ".broker-binding.json")
        except (CoclaError, OSError, ValueError):
            return False
        return binding.get("session", name) == name and binding.get("state") != "stopped"

    def _pending_jobs(self, name: str, terminal: str) -> list[str]:
        """Jobs of session NAME's current worker that may still write a result."""
        pending = []
        for request_file in self.jobs.glob("*/request.json"):
            try:
                request = read_json(request_file)
            except (CoclaError, OSError, ValueError):
                continue
            if request.get("session") == name and request.get("terminal") == terminal and request.get("state") in {
                    "running", "recovered_waiting", "interrupted_unknown"}:
                pending.append(request.get("job_id"))
        return pending

    def stop_orphaned_sessions(self) -> list[str]:
        """Stop idle workers whose directory is gone (a client removed its worktree but not the session)."""
        stopped = []
        for name, record in self._sessions().items():
            if Path(record["cwd"]).exists() or self._worker_state(record["terminal"]) != "idle":
                continue
            try:
                self.stop_session(name, orphan_terminal=record["terminal"])
            except (CoclaError, OSError):
                continue  # busy, changed, or hc failed: the next sweep tries again
            stopped.append(name)
        return stopped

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

    def _decline_hooks(self, terminal: str, agent: str, wait: float = 10) -> bool:
        """Answer the agent's hook-review dialog (HOOK_DIALOGS) with Esc (continue without trusting)
        and wait for the worker to settle. Declining is the safe answer: hooks stay off for this
        worker, and trusting them stays the owner's call. Only the screen's last lines count, where the
        dialog sits, so earlier output that quotes it does not."""
        try:
            lines = [line for line in str(self.hc.read(terminal).get("text", "")).splitlines() if line.strip()]
        except CoclaError:
            return False
        tail = "\n".join(lines[-12:])
        if not all(marker in tail for marker in HOOK_DIALOGS[agent]):
            return False
        try:
            self.hc.keys(terminal, "esc")
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                status = self.hc.get(terminal).get("status")
                if (status.get("state") if isinstance(status, dict) else status) in {"idle", "done"}:
                    break
                time.sleep(0.5)
        except CoclaError:
            pass  # the caller reads the status again and fails closed if it is still missing
        return True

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

    LATE_RESULT_POLL_SECONDS = 5.0

    def _await_late_result(self, job_id: str, terminal: str, deadline: float) -> None:
        """Wait for a result that arrives after the worker's turn ended.

        Agents such as Muse Code move a long build or test to the background and end the turn;
        a new turn starts when it finishes. Asking for the result at the first turn end would cut
        the job short, so wait while the worker works again, and stop waiting (and let the repair
        prompt follow) only once it has stayed idle without a result for the grace period.
        """
        grace = self.config.implement_idle_grace_seconds
        idle_since = None
        while True:
            try:
                self._read_result(job_id)
                return
            except CoclaError as exc:
                if exc.code != "not_found":
                    return
            now = time.monotonic()
            if now >= deadline or (self._job_dir(job_id) / "cancel-requested.json").exists():
                return
            try:
                semantic = self.hc.get(terminal).get("status")
            except CoclaError:
                return
            state = semantic.get("state") if isinstance(semantic, dict) else semantic
            if state in {"idle", "done"}:
                idle_since = now if idle_since is None else idle_since
                if now - idle_since >= grace:
                    return
            else:
                idle_since = None
            time.sleep(min(self.LATE_RESULT_POLL_SECONDS, max(0.0, deadline - now)))

    def _result_exists(self, job_id: str) -> bool:
        try:
            self._read_result(job_id)
            return True
        except CoclaError:
            return False

    def _timed_out(self, job_dir: Path, request: dict, terminal: str) -> CoclaError:
        """Stop a worker still working past the job's time limit, and say so in the error."""
        working = None
        try:
            status = self.hc.get(terminal).get("status")
            working = (status.get("state") if isinstance(status, dict) else status) in {"working", "blocked"}
            if working:
                self.hc.interrupt(terminal)
        except CoclaError:
            pass
        request.update(state="protocol_incomplete", error_code="job_timeout", worker_left_working=working)
        atomic_json(job_dir / "request.json", request)
        return CoclaError(
            "job_timeout", "the worker did not finish within the time limit"
            + ("; it was still working and was interrupted" if working else ""),
            details={"job_id": request["job_id"], "worker_left_working": working},
        )

    def _check_implement(self, request: dict, result: dict) -> dict:
        """Run herdr-cocla's own Git check once and attach it to the worker's result."""
        if "git_check" not in request:
            try:
                check = gitguard.verify(Path(request["working_directory"]), request["git_before"])
            except CoclaError as exc:
                check = {"ok": False, "violations": [f"the Git check could not run: {exc.message}"]}
            request["git_check"] = check
        return self._apply_git_check(result, request["git_check"])

    @staticmethod
    def _apply_git_check(result: dict, check: dict) -> dict:
        """A Git violation fails the job whatever the worker reported."""
        result = {**result, "git_check": check}
        if check.get("ok"):
            result["files_changed_observed"] = check["files_changed"]
        else:
            result["error"] = {
                "code": "git_state_changed",
                "message": "the worker changed Git state: " + "; ".join(check["violations"]),
                "worker_status": result.get("status"),
                "worker_error": result.get("error"),
            }
            result["status"] = "failed"
        return result

    def _continuable(self, job_id: str, cwd: str) -> dict:
        """The Git check of a finished implement job in this worktree, to continue from."""
        try:
            prior = read_json(self._job_dir(job_id) / "request.json")
        except CoclaError as exc:
            raise CoclaError("continue_mismatch", f"unknown job to continue: {job_id}") from exc
        check = prior.get("git_check") or {}
        if prior.get("mode") != "implement" or Path(prior.get("working_directory", "")).resolve() != Path(cwd).resolve():
            raise CoclaError("continue_mismatch", "the job to continue is not an implement job in this worktree")
        if not check.get("ok") or not check.get("worktree_tree"):
            raise CoclaError("continue_mismatch", "the job to continue has no passing Git check to continue from")
        return check

    def _prompt(self, request: dict) -> str:
        result_path = request["result_path"]
        if request.get("continue_from"):
            request = {**request, "task": (
                f"This continues job {request['continue_from']}: the worktree already holds that job's uncommitted"
                f" changes. Build on them; do not start over.\n\n{request['task']}"
            )}
        return f"""{self._attempt_header(request)}Mode: {request['mode']}
{POLICIES[request.get('permission', 'read_only')].format(cwd=request['working_directory'])}

Task:
{request['task']}

Work normally in this interactive {AGENTS[request.get('agent', 'claude')].display} session and keep your normal answer visible.
Before finishing the turn, write the final machine-readable result to:
{result_path}

Write a temporary file in the same directory and atomically rename it to result.json.{self._workspace_result_note(request)}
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
    def _workspace_result_note(request: dict) -> str:
        if not request.get("workspace_result_dir"):
            return ""
        return (
            "\nThat directory is inside the worktree only so that your sandbox can write it; it is not part of"
            "\nthe change. Do not stage it or list it in files_changed; herdr-cocla moves the file out and removes"
            "\nthe directory."
        )

    @staticmethod
    def _attempt_header(request: dict) -> str:
        attempt = request["submission_attempt"]
        return (
            f"HERDR-COCLA {attempt['kind']}\nProtocol: {PROTOCOL_VERSION}\n"
            f"Job ID: {request['job_id']}\nAttempt ID: {attempt['id']}\n"
        )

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
        self._collect_workspace_result(job_id)
        value = read_json(self._job_dir(job_id) / "result.json", max_bytes=self.config.max_result_bytes)
        return self._validate_result(value, job_id)

    def _collect_workspace_result(self, job_id: str) -> None:
        """Move a result the worker wrote inside its worktree into the private job directory.

        The worktree copy is removed, so it never shows up in the Git check or the diff.
        """
        directory = self._job_dir(job_id)
        try:
            request = read_json(directory / "request.json")
        except CoclaError:
            return
        if not request.get("workspace_result_dir"):
            return
        source_dir = Path(request["workspace_result_dir"])
        source = source_dir / "result.json"
        if source_dir.is_symlink() or source.is_symlink():
            raise CoclaError("invalid_result", "the worktree result path must not be a symbolic link")
        if source.exists() and not (directory / "result.json").exists():
            value = read_json(source, max_bytes=self.config.max_result_bytes, restrict_permissions=False)
            atomic_json(directory / "result.json", value)
        if source_dir.is_dir() and (directory / "result.json").exists():
            shutil.rmtree(source_dir)

    @contextmanager
    def _lock_for_submission(self, directory: Path, request: dict, wait_seconds: float):
        try:
            with ExitStack() as locks:
                locks.enter_context(terminal_lock(self.root, request["terminal"], wait_seconds=wait_seconds))
                if request["mode"] == "implement":
                    # One writer per worktree, whichever worker: the clean check runs only at the start.
                    path = os.fsencode(str(Path(request["working_directory"]).resolve()))
                    try:
                        locks.enter_context(
                            terminal_lock(self.root, f"worktree-{hashlib.sha256(path).hexdigest()[:32]}")
                        )
                    except CoclaError as exc:
                        if exc.code != "session_busy":
                            raise
                        raise CoclaError(
                            "worktree_busy", f"another implement job is running in {request['working_directory']}",
                        ) from exc
                yield
        except CoclaError as exc:
            if request["state"] == "created":
                request["state"] = "not_sent"
                request["error_code"] = exc.code
                atomic_json(directory / "request.json", request)
            raise

    def delegate(
        self,
        session_name: str,
        mode: str,
        task: str,
        *,
        wait_lock: float = 0,
        callback_terminal: str | None = None,
        job_id: str | None = None,
        expected_cwd: Path | None = None,
        continue_from: str | None = None,
    ) -> dict:
        if mode not in MODES:
            raise CoclaError("invalid_mode", f"mode must be one of: {', '.join(sorted(MODES))}")
        if not task.strip() or len(task) > 100_000:
            raise CoclaError("invalid_task", "task must contain 1 to 100000 characters")
        if mode == "implement" and not self.config.implement_enabled:
            raise CoclaError(
                "implement_disabled",
                "implement jobs are off; enable them with: herdr-cocla config set implement_enabled true",
            )
        session = self.session(session_name)
        if expected_cwd is not None and Path(session["cwd"]).resolve() != expected_cwd.resolve():
            raise CoclaError("session_cwd_mismatch", "registered session directory differs from the expected repository")
        prior_check = self._continuable(continue_from, session["cwd"]) if continue_from else None
        if prior_check is not None and mode != "implement":
            raise CoclaError("continue_mismatch", "only an implement job can continue another")
        self._check_session_budget(session)
        terminal = session["terminal"]
        if callback_terminal:
            if not TERMINAL_RE.fullmatch(callback_terminal):
                raise CoclaError("invalid_callback", "callback terminal address is invalid")
            callback_state = self.hc.get(callback_terminal)
            if callback_state.get("state") == "finished":
                raise CoclaError("invalid_callback", "callback terminal is not live")
        job_dir = self._job_dir(job_id if job_id is not None else _uuid7())
        job_id = job_dir.name
        spec = AGENTS[session.get("agent", "claude")]
        workspace_result_dir = (
            Path(session["cwd"]) / f".herdr-cocla-{job_id}" if mode == "implement" and spec.result_in_workspace else None
        )
        try:
            job_dir.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise CoclaError("job_exists", "job ID has already been used", details={"job_id": job_id}) from exc
        request = {
            "protocol_version": PROTOCOL_VERSION,
            "job_id": job_id,
            "created_at": utc_now(),
            "mode": mode,
            "working_directory": session["cwd"],
            "permission": "worktree_write" if mode == "implement" else "read_only",
            "task": task,
            "session": session_name,
            "agent": session.get("agent", "claude"),
            "terminal": terminal,
            "result_path": str((workspace_result_dir or job_dir) / "result.json"),
            "state": "created",
        }
        if workspace_result_dir is not None:
            request["workspace_result_dir"] = str(workspace_result_dir)
        if observation := session.get("observation"):
            request["claude_instance"] = observation["instance"]
        if callback_terminal:
            request["callback_terminal"] = callback_terminal
        if continue_from:
            request["continue_from"] = continue_from
        atomic_json(job_dir / "request.json", request)

        with self._lock_for_submission(job_dir, request, wait_lock):
            terminal_state = self.hc.get(terminal)
            semantic = terminal_state.get("status")
            semantic_state = semantic.get("state") if isinstance(semantic, dict) else semantic
            spec = AGENTS[request["agent"]]
            app = semantic.get("app") if isinstance(semantic, dict) else None
            if isinstance(app, str) and app != spec.hc_app:
                raise CoclaError(
                    "agent_mismatch", f"session {session_name} expected {spec.display}, but the terminal runs {app}",
                    details={"job_id": job_id, "terminal": terminal},
                )
            if not semantic_state and spec.name in HOOK_DIALOGS and self._decline_hooks(terminal, spec.name):
                terminal_state = self.hc.get(terminal)
                semantic = terminal_state.get("status")
                semantic_state = semantic.get("state") if isinstance(semantic, dict) else semantic
            if semantic_state not in {"idle", "done"}:
                message = f"{spec.display} terminal must report idle or done, got {semantic_state or 'unknown'}"
                if not semantic_state:
                    message += (
                        f"; the agent may be waiting at a startup prompt (workspace trust, update, sign-in):"
                        f" check `hc read {terminal}`"
                    )
                details = {"job_id": job_id, "terminal": terminal}
                if not semantic_state:  # the owner sees what the worker waits at (hooks to trust, sign-in)
                    try:
                        screen = self.hc.read(terminal)
                    except CoclaError:
                        screen = None
                    if isinstance(screen, dict):
                        # Untrusted text from the worker's terminal: shown to the owner, never acted on.
                        details["screen_untrusted"] = str(screen.get("text", ""))[-2000:]
                raise CoclaError(
                    "agent_status_unavailable" if not semantic_state else "not_ready", message, details=details,
                )
            if mode == "implement":
                # Before the job is marked running: a dirty or mid-operation worktree is a preflight error.
                request["git_before"] = gitguard.snapshot(Path(session["cwd"]), prior_check)
                if request.get("workspace_result_dir"):
                    # After the clean-worktree check; herdr-cocla moves the result out and removes it.
                    Path(request["workspace_result_dir"]).mkdir(mode=0o700)
            request["turn_before"] = terminal_state.get("turn")
            request["core_generation"] = self._core_generation()
            request["state"] = "running"
            request["submission_attempt"] = {"id": uuid.uuid4().hex, "kind": "DELEGATED JOB"}
            atomic_json(job_dir / "request.json", request)
            try:
                timeout = self.config.implement_timeout_seconds if mode == "implement" else self.config.send_timeout_seconds
                sent_at = time.monotonic()
                self.hc.send_wait(terminal, self._prompt(request), timeout)
            except CoclaError as exc:
                kind = exc.details.get("hc_kind")
                # unavailable is also "the core is restarting", which may come after typing: only hc's
                # explicit "nothing was typed" (a worker still starting, e.g. under a startup dialog) counts.
                untyped = kind == "unavailable" and str(exc.details.get("hc_hint", "")).startswith("nothing was typed")
                if exc.code == "hc_failed" and (kind in {"not_found", "finished", "invalid_params"} or untyped):
                    code = "not_ready" if untyped else exc.code
                    request.update(state="not_sent", error_code=code, hc_kind=kind)
                    atomic_json(job_dir / "request.json", request)
                    if request.get("workspace_result_dir"):
                        shutil.rmtree(request["workspace_result_dir"], ignore_errors=True)
                    if code == "not_ready":  # the broker retries it, like a busy worker
                        raise CoclaError(
                            "not_ready", f"{spec.display} terminal took no input: {exc.message}",
                            details={"job_id": job_id, "terminal": terminal, "hc_hint": exc.details.get("hc_hint")},
                        ) from exc
                if exc.code == "hc_timeout" or "timeout" in str(exc.details.get("hc_kind", "")):
                    raise self._timed_out(job_dir, request, terminal) from exc
                raise
            request["submission_attempt"]["send_returned_at"] = utc_now()
            atomic_json(job_dir / "request.json", request)
            cancel_path = job_dir / "cancel-requested.json"
            if cancel_path.exists():
                request["state"] = "cancelled"
                request["cancelled_at"] = utc_now()
                atomic_json(job_dir / "request.json", request)
                return {"ok": True, "job_id": job_id, "cancelled": True}
            if mode == "implement":
                self._await_late_result(job_id, terminal, sent_at + timeout)
                if time.monotonic() >= sent_at + timeout and not self._result_exists(job_id):
                    raise self._timed_out(job_dir, request, terminal)
            try:
                result = self._read_result(job_id)
            except CoclaError as first:
                if not self.config.repair_invalid_result or first.code not in {"not_found", "invalid_json", "invalid_result"}:
                    request["state"] = "protocol_incomplete"
                    atomic_json(job_dir / "request.json", request)
                    raise CoclaError("protocol_incomplete", first.message, details={"job_id": job_id}) from first
                request.setdefault("prior_submission_attempts", []).append(request["submission_attempt"])
                request["submission_attempt"] = {"id": uuid.uuid4().hex, "kind": "RESULT REPAIR"}
                atomic_json(job_dir / "request.json", request)
                repair = (
                    self._attempt_header(request)
                    + "The required result artifact is missing or invalid "
                    f"({first.message}). Do not redo the task. Write a valid result.json now at {request['result_path']}."
                )
                self.hc.send_wait(terminal, repair, min(self.config.send_timeout_seconds, 120))
                try:
                    result = self._read_result(job_id)
                except CoclaError as second:
                    request["state"] = "protocol_incomplete"
                    atomic_json(job_dir / "request.json", request)
                    raise CoclaError("protocol_incomplete", second.message, details={"job_id": job_id}) from second
            if mode == "implement":
                result = self._check_implement(request, result)
            request["state"] = "finished"
            request["completed_at"] = utc_now()
            request["session_accounted"] = False
            if limits := self._rate_limits(request):
                request["rate_limits"] = limits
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
            if request.get("git_check"):
                result = self._apply_git_check(result, request["git_check"])
        return {"ok": True, "job_id": job_id, "request": request, "result": result}

    def wait_job(self, job_id: str, timeout: int = 300) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                result = self._read_result(job_id)
                request = read_json(self._job_dir(job_id) / "request.json")
                if not request.get("git_before"):
                    return {"ok": True, "job_id": job_id, "result": result}
                # Implement jobs: report only after herdr-cocla's own Git check
                # (made by delegate, or by job recover if delegate did not finish).
                if request.get("git_check"):
                    return {"ok": True, "job_id": job_id, "result": self._apply_git_check(result, request["git_check"])}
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

    def _worker_state(self, terminal: str | None) -> str | None:
        """working, idle or gone for a job's terminal; None when hc cannot say."""
        if not terminal:
            return None
        try:
            got = self.hc.get(terminal)
        except CoclaError as exc:
            return "gone" if exc.details.get("hc_kind") in {"not_found", "finished"} else None
        if got.get("state") == "finished":
            return "gone"
        semantic = got.get("status")
        state = semantic.get("state") if isinstance(semantic, dict) else semantic
        return "working" if state in {"working", "blocked"} else "idle" if state in {"idle", "done"} else None

    def _recover_one(self, directory: Path, current_generation: dict) -> dict:
        outcome = self._recover_job(directory, current_generation)
        if outcome.get("state") in {"running", "recovered_waiting", "interrupted_unknown"}:
            outcome["worker"] = outcome.get("worker") or self._worker_state(read_json(directory / "request.json").get("terminal"))
        return outcome

    def _recover_job(self, directory: Path, current_generation: dict) -> dict:
        request = read_json(directory / "request.json")
        state = request.get("state")
        if state in {"interrupted_unknown", "running"} and self._result_exists(request["job_id"]) \
                and self._worker_state(request.get("terminal")) == "working":
            # A result written mid-turn: check the worktree only once the worker's turn has ended.
            return {"job_id": request.get("job_id"), "state": state, "changed": False, "worker": "working"}
        if state == "interrupted_unknown" and self._result_exists(request["job_id"]):
            state = None  # delivery was unknown, but the worker had the task: take its late result
        if state in {"finished", "cancelled", "protocol_incomplete", "interrupted_unknown", "not_sent"}:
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
        if request.get("git_before"):
            self._check_implement(request, result)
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
                    outcome = self._recover_one(directory, current_generation)
                    if input_observed(self.root, snapshot):
                        outcome["claude_input_observed"] = True
                    recovered.append(outcome)
            except CoclaError as exc:
                if exc.code != "session_busy":
                    raise
                recovered.append({"job_id": snapshot.get("job_id"), "state": snapshot.get("state"), "changed": False, "active": True})
        return {"ok": True, "jobs": recovered}

    def live_sessions(self) -> list[str]:
        """Registered sessions whose terminal still runs."""
        live = []
        for name, record in self._sessions().items():
            try:
                if self.hc.get(record["terminal"]).get("state") not in {None, "finished"}:
                    live.append(name)
            except CoclaError:
                continue
        return live

    def forget_finished_sessions(self) -> list[str]:
        """Drop registrations whose terminal has finished or is gone (hc says so; other errors keep them)."""
        gone = []
        for name, record in self._sessions().items():
            try:
                if self.hc.get(record["terminal"]).get("state") == "finished":
                    gone.append(name)
            except CoclaError as exc:
                if exc.details.get("hc_kind") == "not_found":
                    gone.append(name)
        for name in gone:
            self.forget_session(name)
        return gone

    def _rate_limits(self, request: dict) -> dict | None:
        """Claude Code's last status line rate limits, when the worker is observed."""
        instance = request.get("claude_instance")
        if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
            return None
        try:
            snapshot = read_json(self.root / "claude-observations" / instance / "StatusLine.json",
                                 restrict_permissions=False)
        except CoclaError:
            return None
        limits = snapshot.get("rate_limits") or (snapshot.get("status_line") or {}).get("rate_limits")
        return limits if isinstance(limits, dict) else None

    def list_jobs(self, *, state: str | None = None, limit: int = 100) -> list[dict]:
        jobs = []
        for directory in self.jobs.iterdir():
            try:
                request = read_json(directory / "request.json")
            except (CoclaError, OSError):
                continue
            if state and request.get("state") != state:
                continue
            jobs.append({key: request.get(key) for key in (
                "job_id", "state", "mode", "session", "agent", "created_at", "completed_at", "error_code",
            )} | {"working_directory": request.get("working_directory"),
                  "duration_seconds": _seconds_between(request.get("created_at"), request.get("completed_at")),
                  "rate_limits": request.get("rate_limits")})
        jobs.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        return jobs[:limit]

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
        stopped = self.stop_orphaned_sessions()
        return {"ok": True, "removed": removed, "sessions_stopped": stopped,
                "sessions_forgotten": self.forget_finished_sessions()}


def _seconds_between(start, end) -> float | None:
    try:
        parse = lambda value: datetime.fromisoformat(str(value).replace("Z", "+00:00"))  # noqa: E731
        return round((parse(end) - parse(start)).total_seconds(), 1)
    except ValueError:
        return None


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
    for spec in AGENTS.values():
        if spec.name == "claude":
            continue
        command = getattr(config, spec.command_key)
        found = shutil.which(command)
        checks.append({
            "name": spec.name, "ok": True, "warning": not found,
            "detail": found or f"not found; required only to delegate to or launch {spec.display}",
        })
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

