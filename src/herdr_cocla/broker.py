from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Event
from typing import Iterator

from .config import state_dir
from .errors import CoclaError
from .failures import classify
from .hc import HcClient, TERMINAL_RE
from .service import NAME_RE
from .observation import input_observed
from .storage import atomic_json, ensure_private_dir, process_instance, read_json, utc_now

RETRYABLE_PREFLIGHT = {"session_busy", "not_ready", "agent_status_unavailable"}
RETRY_WINDOW_SECONDS = 600
MAX_RETRY_DELAY = 30

QUEUE_MODES = ("review", "implement")
REQUEST_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


class ReviewBroker:
    def __init__(
        self, directory: Path, repo: Path, session: str, *,
        notify_terminal: str | None = None, hc: HcClient | None = None, require_repo: bool = True,
    ):
        self.directory = directory.expanduser()
        self.repo = repo.expanduser().resolve()
        if require_repo and not self.repo.is_dir():
            raise CoclaError("invalid_repo", "review repository must be an existing directory")
        if not NAME_RE.fullmatch(session):
            raise CoclaError("invalid_name", "invalid registered session name")
        if notify_terminal is not None and not TERMINAL_RE.fullmatch(notify_terminal):
            raise CoclaError("invalid_notify_terminal", "notification terminal must be a local address such as t22")
        self.session = session
        self.notify_terminal = notify_terminal
        # Set when the broker stopped because a newer herdr-cocla was installed: the caller re-executes it.
        self.upgraded = False
        self.hc = hc or HcClient()
        self.inbox = self.directory / "requests"
        self.results = self.directory / "results"
        self.inflight = self.directory / "inflight"
        self.rejected = self.directory / "rejected"
        self.attempts = self.directory / "attempts"
        self.lock_file = self.directory / ".broker.lock"
        self.binding_file = self.directory / ".broker-binding.json"

    def binding(self) -> dict:
        return {"repo": str(self.repo), "session": self.session, "state_dir": str(state_dir().resolve())}

    def runtime(self, instance: str) -> dict:
        try:
            release = version("herdr-cocla")
        except PackageNotFoundError:
            release = None
        return {
            **self.binding(), "schema": 2, "instance": instance, "stop_protocol": 1,
            "queue": str(self.directory.resolve()), "pid": os.getpid(),
            "started_at": utc_now(), "process_instance": process_instance(os.getpid()),
            "version": release, "state": "starting",
        }

    def stop_file(self, instance: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", instance):
            raise CoclaError("invalid_broker_identity", "invalid broker instance ID")
        return self.directory / f".broker-stop-{instance}.json"

    def is_running(self) -> bool:
        if os.name != "posix":
            raise CoclaError("unsupported_platform", "the review broker requires POSIX file locking")
        import fcntl

        try:
            fd = os.open(self.lock_file, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    @staticmethod
    def _cli(*args: str) -> dict:
        try:
            child = subprocess.run(
                [sys.executable, "-P", "-m", "herdr_cocla", *args, "--json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                check=False,
            )
        except OSError as exc:
            raise CoclaError("cli_unavailable", str(exc)) from exc

        try:
            reply = json.loads(child.stdout if child.returncode == 0 else child.stderr)
        except (ValueError, RecursionError):
            reply = None
        if child.returncode == 0 and isinstance(reply, dict) and reply.get("ok") is True:
            return reply

        error = reply.get("error") if isinstance(reply, dict) else None
        if isinstance(error, dict) and isinstance(error.get("code"), str) and isinstance(error.get("message"), str):
            details = error.get("details")
            raise CoclaError(error["code"], error["message"], details=details if isinstance(details, dict) else None)
        raise CoclaError("cli_result_unknown", f"herdr-cocla returned no valid response (exit {child.returncode})")

    GONE_CHECK_SECONDS = 30

    @staticmethod
    def _installed_version() -> str | None:
        try:
            return version("herdr-cocla")
        except (PackageNotFoundError, OSError, ValueError):
            return None  # mid-reinstall, or a source checkout

    def _gone(self) -> str | None:
        """Why this broker has nothing left to serve: its repository or worker is gone."""
        if not self.repo.is_dir():
            return "repo_missing"
        try:
            self._verify_session()
        except CoclaError as exc:
            if exc.code in {"session_unavailable", "session_not_found", "session_cwd_mismatch"} or (
                exc.details.get("hc_kind") in {"not_found", "finished"}
            ):
                return exc.code
        return None

    def _verify_session(self) -> None:
        session = self._cli("session", "show", self.session)["session"]
        if Path(session["cwd"]).resolve() != self.repo:
            raise CoclaError("session_cwd_mismatch", "registered session directory differs from the broker repository")
        if session["terminal_state"].get("state") == "finished":
            raise CoclaError("session_unavailable", "registered worker terminal has finished")

    @contextmanager
    def _watch_requests(self) -> Iterator[Event]:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
            from watchdog.observers.polling import PollingObserver
        except ImportError as exc:
            raise CoclaError("watchdog_unavailable", "install herdr-cocla with its watchdog dependency") from exc

        inbox = self.inbox.absolute()
        changed = Event()

        class RequestEvents(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.event_type in {"created", "deleted", "modified", "moved", "closed"}:
                    for path in (event.src_path, event.dest_path):
                        if not path:
                            continue
                        entry = Path(os.fsdecode(path))
                        if entry == inbox or (entry.parent == inbox and entry.suffix == ".json"):
                            changed.set()
                            return

        observer = Observer()
        if isinstance(observer, PollingObserver):
            raise CoclaError("native_watch_unavailable", "watchdog could not select a native filesystem observer")
        handler = RequestEvents()
        observer.schedule(handler, str(inbox), recursive=False)
        # Watch the parent as well so replacing the inbox wakes the broker.
        observer.schedule(handler, str(inbox.parent), recursive=False)
        observer.start()
        try:
            yield changed
        finally:
            observer.stop()
            observer.join()

    def serve(self, *, ready_file: Path | None = None) -> None:
        if os.name != "posix":
            raise CoclaError("unsupported_platform", "the review broker requires POSIX file locking")
        import fcntl

        try:
            for path in (self.directory, self.inbox, self.results, self.inflight, self.rejected):
                ensure_private_dir(path)
            lock_fd = os.open(
                self.lock_file,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
            with os.fdopen(lock_fd, "r+b") as lock:
                deadline = time.monotonic() + 0.25
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as exc:
                        if time.monotonic() >= deadline:
                            raise CoclaError("broker_busy", "a broker is already serving this directory") from exc
                        time.sleep(0.025)
                instance = uuid.uuid4().hex
                runtime = self.runtime(instance)
                stop = self.stop_file(instance)

                stop_reason = None

                def publish_state(state: str) -> None:
                    extra = {"stop_reason": stop_reason} if stop_reason else {}
                    atomic_json(self.binding_file, {**runtime, "state": state, **extra})

                publish_state("starting")
                clean_stop = False
                try:
                    self._verify_session()
                    self._recover()
                    inbox_stat = self.inbox.stat()
                    with self._watch_requests() as changed:
                        publish_state("ready")
                        if ready_file is not None and ready_file.parent.is_dir():
                            try:
                                atomic_json(ready_file, {"ready": True, "instance": instance})
                            except FileNotFoundError:
                                if ready_file.parent.is_dir():
                                    raise
                        print(f"Review broker listening in {self.inbox}", file=sys.stderr, flush=True)
                        next_check = time.monotonic() + self.GONE_CHECK_SECONDS
                        while not stop.is_file():
                            if time.monotonic() >= next_check:
                                next_check = time.monotonic() + self.GONE_CHECK_SECONDS
                                stop_reason = self._gone()
                                installed = self._installed_version()
                                if not stop_reason and runtime["version"] and installed and installed != runtime["version"]:
                                    # Between jobs only: a delegate is synchronous, so none runs now.
                                    stop_reason = "upgraded"
                                    self.upgraded = True
                                if stop_reason:
                                    # Waiters see the stopped broker and report broker_dead.
                                    print(f"Review broker stopping: {stop_reason}", file=sys.stderr, flush=True)
                                    break
                            changed.clear()
                            if not os.path.samestat(inbox_stat, self.inbox.stat()):
                                raise CoclaError("inbox_replaced", f"request directory changed; restart the broker: {self.inbox}")
                            self._scan_requests(stop=stop)
                            if not stop.is_file():
                                changed.wait(0.5)
                        publish_state("draining")
                    clean_stop = True
                finally:
                    # The synchronous delegate has returned before the claim boundary is reached.
                    publish_state(("restarting" if self.upgraded else "stopped") if clean_stop else "failed")
                    stop.unlink(missing_ok=True)
        except OSError as exc:
            raise CoclaError("broker_io_error", str(exc)) from exc

    @staticmethod
    def _recovery(job_id: str) -> str:
        return (
            f"On the herdr-core host, run herdr-cocla job recover {job_id}, then "
            f"herdr-cocla job get {job_id}. If the job is unknown, inspect the worker "
            "session before deciding whether to submit a new request with a new ID."
        )

    def _recover(self) -> None:
        for claim in sorted(self.inflight.glob("*.json")):
            request_id = claim.stem
            result = self.results / claim.name
            if not result.exists():
                claim_record = read_json(claim)
                job_id = str(uuid.UUID(claim_record["job_id"]))
                reason = self._not_sent_reason(job_id)
                if reason in RETRYABLE_PREFLIGHT and self._defer(
                    claim.name, job_id, reason, expected_identity=claim_record.get("request_identity"),
                ):
                    claim.unlink()
                    continue
                error = (
                    CoclaError(reason, "the worker agent was not sent this request")
                    if reason else CoclaError("interrupted_unknown", "broker stopped before publishing a result; delivery is unknown",
                                    details=self._delivery_evidence(job_id))
                )
                self._fail(result, request_id, error, job_id=job_id)
            claim.unlink()
            (self.attempts / claim.name).unlink(missing_ok=True)

    def _publish(self, path: Path, request_id: str, reply: dict, state: str) -> None:
        atomic_json(path, reply)
        terminal = self.notify_terminal
        if terminal is None or not REQUEST_ID.fullmatch(request_id):
            return
        result_path = json.dumps(str(path.absolute())).replace("$", "\\u0024").replace("`", "\\u0060")
        message = f"HERDR_COCLA_REVIEW id={request_id} status={state}. Read shared JSON: {result_path}"
        try:
            target = self.hc.get(terminal, timeout=5)
            if not isinstance(target, dict) or not target.get("state"):
                raise CoclaError("invalid_terminal_status", "hc returned no terminal state")
            if target["state"] == "finished":
                raise CoclaError("terminal_closed", "notification terminal has finished")
            sent = self.hc.send(terminal, message)
            if not isinstance(sent, dict) or sent.get("started") is False or sent.get("ok") is False:
                raise CoclaError("delivery_declined", "hc did not deliver the notification")
        except (CoclaError, OSError, ValueError) as exc:
            reason = exc.code if isinstance(exc, CoclaError) else type(exc).__name__
            print(f"Review notification failed: id={request_id} terminal={terminal} reason={reason}", file=sys.stderr)

    def _stop_failure(self, job_id: str | None) -> str | None:
        """Claude Code's StopFailure reason (rate_limit, ...) recorded during this job, if any."""
        if not job_id:
            return None
        request = self._job_request(job_id)
        instance = request.get("claude_instance")
        if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
            return None
        path = state_dir() / "claude-observations" / instance / "StopFailure.json"
        try:
            created = datetime.fromisoformat(str(request.get("created_at")).replace("Z", "+00:00")).timestamp()
            if path.stat().st_mtime < created:
                return None
            reason = read_json(path, max_bytes=4096, restrict_permissions=False).get("reason")
        except (CoclaError, OSError, ValueError, RecursionError):
            return None
        return reason if isinstance(reason, str) else None

    def _fail(self, path: Path, request_id: str, error: CoclaError, *, job_id: str | None = None) -> None:
        reply = {"id": request_id, **error.envelope(),
                 "failure": classify(error.code, stop_failure=self._stop_failure(job_id))}
        if job_id:
            reply.update({"job_id": job_id, "recovery": ReviewBroker._recovery(job_id)})
        state = "interrupted_unknown" if error.code == "interrupted_unknown" else "failed"
        self._publish(path, request_id, reply, state)

    @staticmethod
    def _task(path: Path) -> tuple[str, str, str | None]:
        """The task, mode and continued job of a queued request: {id, task[, mode][, continue_from]}."""
        request = read_json(path, max_bytes=1_000_000)
        if not {"id", "task"} <= set(request) <= {"id", "task", "mode", "continue_from"}:
            raise CoclaError("invalid_request_fields", "request must contain id, task, and optionally mode and continue_from")
        continue_from = request.get("continue_from")
        if continue_from is not None and (
            request.get("mode") != "implement" or not isinstance(continue_from, str)
            or not re.fullmatch(r"[0-9a-f-]{36}", continue_from)
        ):
            raise CoclaError("invalid_request_fields", "continue_from must be a job ID, on an implement request")
        mode = request.get("mode", "review")
        if mode not in QUEUE_MODES:
            raise CoclaError("invalid_mode", f"mode must be one of: {', '.join(QUEUE_MODES)}")
        if request["id"] != path.stem:
            raise CoclaError("invalid_request_id", "request id must match its filename")
        task = request["task"]
        if not isinstance(task, str) or not task.strip() or "\0" in task or len(task.encode("utf-8")) > 100_000:
            raise CoclaError("invalid_task", "task must be nonempty UTF-8 text of at most 100000 bytes, with no NUL")
        return task, mode, continue_from

    def _scan_requests(self, *, stop: Path | None = None) -> None:
        arrivals = []
        for request in self.inbox.glob("*.json"):
            try:
                arrivals.append((request.lstat().st_mtime_ns, request.name, request))
            except FileNotFoundError:
                continue
        for history in self.attempts.glob("*.json"):
            if self._request_identity(history.name) is None and not (self.inflight / history.name).exists():
                history.unlink(missing_ok=True)
        for _, _, request in sorted(arrivals):
            if stop is not None and stop.is_file():
                return
            if request.is_dir() and not request.is_symlink():
                continue
            if not self._process(request):
                return

    @staticmethod
    def _job_request(job_id: str) -> dict:
        try:
            job = read_json(state_dir() / "jobs" / job_id / "request.json", restrict_permissions=False)
        except (CoclaError, OSError, ValueError, RecursionError):
            return {}
        return job if job.get("job_id") == job_id else {}

    def _delivery_evidence(self, job_id: str) -> dict:
        request = self._job_request(job_id)
        return {"claude_input_observed": True} if input_observed(state_dir(), request) else {}

    def _not_sent_reason(self, job_id: str) -> str | None:
        job = self._job_request(job_id)
        reason = job.get("error_code")
        if job.get("state") == "not_sent" and isinstance(reason, str):
            return reason
        return None

    def _request_identity(self, filename: str) -> list[int] | None:
        try:
            entry = (self.inbox / filename).lstat()
            return [entry.st_dev, entry.st_ino, entry.st_mtime_ns]
        except FileNotFoundError:
            return None

    def _attempt_history(self, filename: str) -> list[dict]:
        try:
            history = read_json(self.attempts / filename)
            identity = self._request_identity(filename)
            if identity is not None and history.get("request_identity") == identity:
                return history.get("attempts", [])
            return []
        except CoclaError as exc:
            if exc.code != "not_found":
                raise
            return []

    def _defer(self, filename: str, job_id: str, reason: str, *, expected_identity=None) -> bool:
        identity = self._request_identity(filename)
        if identity is None or (expected_identity is not None and expected_identity != identity):
            # This attempt never sent input. Leave any replacement to be processed independently.
            (self.attempts / filename).unlink(missing_ok=True)
            return True
        attempts = self._attempt_history(filename)
        now = time.time()
        first = attempts[0] if attempts else {}
        deadline = first.get("deadline", first.get("retry_after", now) + RETRY_WINDOW_SECONDS)
        if not attempts or attempts[-1]["job_id"] != job_id:
            delay = min(MAX_RETRY_DELAY, 2 ** min(len(attempts), 5))
            attempts.append({"job_id": job_id, "reason": reason, "retry_after": min(now + delay, deadline),
                             "deadline": deadline})
            atomic_json(self.attempts / filename, {"attempts": attempts, "request_identity": identity})
        return now < deadline

    def _process(self, request: Path) -> bool:
        request_id = request.stem
        if not REQUEST_ID.fullmatch(request_id):
            key = hashlib.sha256(os.fsencode(request.name)).hexdigest()
            rejected = self.rejected / f"{key}.json"
            atomic_json(rejected, {
                "id": None, "filename": os.fsencode(request.name).decode("utf-8", errors="replace"),
                **CoclaError("invalid_request_id", "invalid request filename").envelope(),
            })
        else:
            result = self.results / request.name
            if not result.exists():
                attempts = self._attempt_history(request.name)
                if attempts and time.time() < attempts[-1]["retry_after"]:
                    return False
                if self._review(request, result) is False:
                    return False
        request.unlink(missing_ok=True)
        (self.attempts / request.name).unlink(missing_ok=True)
        return True

    def _review(self, request: Path, result: Path) -> bool | None:
        request_id = request.stem
        try:
            task, mode, continue_from = self._task(request)
        except (CoclaError, OSError, RecursionError, ValueError) as exc:
            error = exc if isinstance(exc, CoclaError) else CoclaError("invalid_request", "request could not be read as UTF-8 JSON")
            self._fail(result, request_id, error)
            return

        job_id = str(uuid.uuid4())
        claim = self.inflight / request.name
        identity = self._request_identity(request.name)
        if identity is None:
            return False
        atomic_json(claim, {"job_id": job_id, "request_identity": identity})
        if not request.exists():  # withdrawn by cancel while it was being claimed
            self._publish(result, request_id, {
                "id": request_id, **CoclaError("cancelled", "cancelled before it was sent").envelope(),
                "failure": classify(result={"status": "cancelled"}),
            }, "cancelled")
            claim.unlink()
            return
        try:
            reply = self._cli(
                "delegate", "--session", self.session, "--mode", mode,
                "--expect-cwd", str(self.repo), "--job-id", job_id, f"--task={task}",
                *(["--continue-from", continue_from] if continue_from else []),
            )
            review = reply.get("result")
            if reply.get("cancelled") is True and reply.get("job_id") == job_id:
                review = {"status": "cancelled", "summary": "cancelled", "error": None}
            if reply.get("job_id") != job_id or not isinstance(review, dict):
                raise CoclaError("no_review_result", "delegate did not return a validated review result")
        except CoclaError as exc:
            if exc.code in RETRYABLE_PREFLIGHT and self._not_sent_reason(job_id) == exc.code:
                if self._defer(claim.name, job_id, exc.code, expected_identity=identity):
                    claim.unlink()
                    # Never sent: drop its job directory so retries do not pile them up.
                    shutil.rmtree(state_dir() / "jobs" / job_id, ignore_errors=True)
                    return False
            if self._job_request(job_id).get("state") == "running":
                exc = CoclaError("interrupted_unknown", "worker delivery could not be confirmed", details={"cause": exc.code, **self._delivery_evidence(job_id)})
            self._fail(result, request_id, exc, job_id=job_id)
        else:
            completed = review.get("status") == "completed"
            reply = {"id": request_id, "ok": completed, "job_id": job_id, "result": review}
            if not completed:
                reply["failure"] = classify(result=review, stop_failure=self._stop_failure(job_id))
            self._publish(result, request_id, reply, "completed" if completed else "failed")
        claim.unlink()
