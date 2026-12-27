from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Sequence

from .agents import AGENTS, TARGETS, parse_target, validate_model
from .broker import QUEUE_MODES, REQUEST_ID, ReviewBroker
from .config import config_path, state_dir
from .errors import CoclaError
from .failures import classify
from .hc import HcClient, TERMINAL_RE
from .service import CoclaService
from .observation import read_observation
from .status import _broker_target
from .storage import atomic_json, ensure_private_dir, process_instance, read_json, terminal_lock


BROKER_START_TIMEOUT = 35


def client_label(client: str) -> str:
    """Herdr label key for the managed client terminal; Codex keeps its original key."""
    return f"herdr-cocla-{client}"


class ReviewWorkflow:
    def __init__(
        self, repo: Path, model: str, *, directory: Path | None = None, session: str | None = None,
        worker_model: str | None = None, require_repo: bool = True,
    ):
        """model is a review target: a Claude alias (opus, sonnet) or a worker agent (claude, codex, muse)."""
        repo = repo.expanduser().resolve()
        self.target = model
        self.worker, default_model = parse_target(model)
        # launch manages a Codex client; other agents ask through submit from their own terminals.
        self.client = AGENTS["codex"]
        session = session or f"{repo.name}-{model}"
        default_queue = Path.home() / "herdr-cocla-reviews" / session
        override = os.environ.get("HERDR_REVIEW_QUEUE")
        queue = Path(directory or override or default_queue).expanduser().resolve()
        self.queue_source = "explicit" if directory else "environment" if override else "default"
        self.broker = ReviewBroker(queue, repo, session, require_repo=require_repo)
        self.model = validate_model(worker_model) if worker_model is not None else default_model

    @contextmanager
    def _queue_control(self):
        import fcntl

        queue = ensure_private_dir(self.broker.directory)
        fd = os.open(queue / ".control.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CoclaError("broker_control_busy", f"broker control operation in progress: {queue}") from exc
            yield
        finally:
            os.close(fd)

    def restart(self, service: CoclaService, *, timeout: float) -> dict:
        with self._queue_control():
            running = self._existing_broker(allow_stopping=True)
            binding = self._read_binding()
            if not binding and self.queue_source == "environment":
                raise CoclaError("broker_target_unverified", "use --directory to confirm the unbound queue from HERDR_REVIEW_QUEUE")
            record = self.prepare_session(service, attach=False)
            if running and not self._stop_broker(binding, timeout):
                return {"ok": False, "queue": str(self.broker.directory), "state": "stop_pending", "timed_out": True}
            try:
                with terminal_lock(service.root, record["terminal"], wait_seconds=min(timeout, 5)):
                    pass
            except CoclaError as exc:
                if exc.code != "session_busy":
                    raise
                raise CoclaError("session_busy", "queue is stopped; retry broker restart after the active delegation",
                                 details={"queue": str(self.broker.directory), "state": "stopped"}) from exc
            terminal = self._start_broker(service.hc, self._system_env())
            return {"ok": True, "queue": str(self.broker.directory), "queue_source": self.queue_source, "broker_terminal": terminal}

    def _restarting(self) -> bool:
        try:
            binding = read_json(self.broker.binding_file, max_bytes=4096, restrict_permissions=False)
            age = time.time() - self.broker.binding_file.stat().st_mtime
        except (CoclaError, OSError):
            return False
        return binding.get("state") == "restarting" and age < 60

    def _control_busy(self) -> bool:
        import fcntl

        try:
            fd = os.open(self.broker.directory / ".control.lock", os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def _stop_broker(self, binding: dict | None, timeout: float) -> bool:
        """Ask the running broker to stop after its current job; False if it is still running at timeout."""
        if binding is None:
            raise CoclaError("broker_identity_unavailable", f"broker identity changed for {self.broker.directory}")
        instance = binding.get("instance")
        if binding.get("stop_protocol") != 1 or not isinstance(instance, str):
            raise CoclaError("legacy_broker", f"stop the legacy broker manually: {self.broker.directory}")
        if binding.get("state") != "stopped":
            atomic_json(self.broker.stop_file(instance), {"instance": instance})
        deadline = time.monotonic() + timeout
        while self.broker.is_running():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        final = read_json(self.broker.binding_file, max_bytes=4096)
        if final.get("instance") != instance or final.get("state") != "stopped":
            raise CoclaError("broker_stop_unconfirmed", "broker exited without confirming a clean stop")
        return True

    def stop(self, service: CoclaService, *, timeout: float, remove_worktree: bool = False) -> dict:
        """Stop the queue's broker (after its current job) and worker; forget the session.

        Works when the repository is gone (a removed worktree), the case that leaves workers behind.
        """
        reply = {"ok": True, "queue": str(self.broker.directory), "session": self.broker.session}
        with self._queue_control():
            if self.broker.is_running():
                if not self._stop_broker(self._read_binding(), timeout):
                    return {**reply, "ok": False, "state": "stop_pending", "timed_out": True}
                reply["broker"] = "stopped"
            else:
                reply["broker"] = "not_running"
            try:
                record = service.session(self.broker.session)
            except CoclaError as exc:
                if exc.code != "session_not_found":
                    raise
                record = None
            if record is not None and Path(record["cwd"]).resolve() != self.broker.repo:
                raise CoclaError("session_cwd_mismatch", f"session {self.broker.session} serves {record['cwd']}, not this repository")
            if record is not None:
                terminal = record["terminal"]
                with terminal_lock(service.root, terminal, wait_seconds=min(timeout, 5)):
                    # Muse Code's TUI runs its session host as a child that outlives hc kill (it is
                    # reparented to the user's systemd), so note the worker's processes first.
                    processes = _worker_processes(service.hc, terminal)
                    try:
                        service.hc.kill(terminal)
                        reply["worker"] = f"killed {terminal}"
                    except CoclaError as exc:
                        if exc.details.get("hc_kind") not in {"not_found", "finished"}:
                            raise
                        reply["worker"] = f"already gone {terminal}"
                    if leftovers := _end_leftovers(processes):
                        reply["leftover_processes_ended"] = leftovers
                    service.forget_session(self.broker.session)
            else:
                reply["worker"] = "not_registered"
        if remove_worktree:
            reply["worktree"] = self._remove_worktree()
        return reply

    def _remove_worktree(self) -> str:
        from . import gitguard

        repo = self.broker.repo
        if not repo.exists():
            return "already removed"
        main = gitguard.main_checkout(repo)
        if main == repo:
            raise CoclaError("not_a_linked_worktree", f"{repo} is the main checkout; refusing to remove it")
        # No --force: a worktree with changes stays, and git says why.
        completed = gitguard._git(main, "worktree", "remove", str(repo), check=False)
        if completed.returncode != 0:
            raise CoclaError("worktree_not_removed", completed.stderr.strip()[:500], details={"worktree": str(repo)})
        return "removed"

    def prepare_session(self, service: CoclaService, *, attach: bool) -> dict:
        session = self.broker.session
        if self.worker.name == "claude":
            record = service.start_session(session, self.broker.repo, model=self.model, reuse_existing=True, observe=True)
        else:
            record = service.start_session(
                session, self.broker.repo, model=self.model, reuse_existing=True, agent=self.worker.name,
            )
        if attach:
            check = f"Check {self.model} with /model" if self.model else "Check the session"
            print(f"{check} in {self.worker.display}, then detach with Ctrl+\\.", file=sys.stderr)
            service.attach(session)
        return record

    def launch(
        self, service: CoclaService, *, attach: bool, reuse_broker: bool,
        codex_args: Sequence[str] = (), adopt_codex: str | None = None, no_attach: bool = False,
        client_command: str | None = None,
    ) -> dict:
        """Start or reuse the worker session, its broker, and the requesting client terminal.

        codex_args holds the client's startup arguments, whichever agent the client is.
        """
        repo = self.broker.repo
        key = hashlib.sha256(os.fsencode(repo)).hexdigest()
        label = f"{client_label(self.client.name)}={key}"
        client = self.client.display
        hc = service.hc
        alternatives = []
        with terminal_lock(service.root, f"launch-{key}", wait_seconds=60):
            terminal = self._find_codex(hc, label, adopt_codex)
            command = None
            if terminal is None:
                try:
                    alternatives = sorted(
                        item["address"] for item in hc.observe_terminals()
                        if isinstance(item.get("address"), str) and TERMINAL_RE.fullmatch(item["address"])
                        and self._is_codex_here(item) and item["address"] not in self._worker_terminals(service)
                    )
                except CoclaError:
                    pass
                if alternatives:
                    print(f"Existing {client} terminals: {', '.join(alternatives)}. To reuse one, use --adopt-codex ID.", file=sys.stderr)
                executable_name = client_command or self.client.name
                executable = shutil.which(executable_name)
                if executable is None:
                    raise CoclaError(f"{self.client.name}_not_found", f"{executable_name} was not found on the launcher's PATH")
                env = self._system_env()
                command = [env, f"PATH={os.environ.get('PATH', os.defpath)}", os.path.abspath(executable), *codex_args]
            with self._queue_control():
                broker_terminal = self._prepare_launch(service, attach, reuse_broker)
            if command is not None:
                terminal = hc.run_background(repo, command, label=label)
            elif adopt_codex is not None:
                hc.label(adopt_codex, label)
        action = "started" if command is not None else "adopted" if adopt_codex else "reused"
        print(f"{client} {terminal} ({action}) in {repo}", file=sys.stderr)
        if action != "started":
            print(f"The existing {client} startup arguments still apply.", file=sys.stderr)
        result = {
            "ok": True, "repo": str(repo), "queue": str(self.broker.directory), "target": self.target,
            "worker_agent": self.worker.name, "worker_session": self.broker.session,
            "client_agent": self.client.name, "client_terminal": terminal, "client_action": action,
            "broker_terminal": broker_terminal, "adoption_candidates": alternatives,
        }
        if self.worker.name == "claude":
            result["claude_session"] = self.broker.session
        if self.client.name == "codex":
            result.update(codex_terminal=terminal, codex_action=action)
        record = service.session(self.broker.session)
        if isinstance(record, dict):
            result["worker_terminal"] = record.get("terminal")
            if self.worker.name == "claude":
                result["claude_terminal"] = record.get("terminal")
                result["claude_observation"] = read_observation(service.root, record)
        if not no_attach:
            try:
                hc.attach(terminal)
            except CoclaError as exc:
                raise CoclaError(exc.code, f"{exc.message}; connect from a terminal using hc attach {terminal}", details=exc.details) from exc
        return result

    def _find_codex(self, hc: HcClient, label: str, adopt: str | None) -> str | None:
        candidates = []
        for item in hc.labeled_terminals(label):
            if item.get("state") == "finished":
                continue
            item_cwd = item.get("cwd")
            if isinstance(item_cwd, str) and Path(item_cwd).resolve() != self.broker.repo:
                raise CoclaError("invalid_codex_terminal", f"managed {self.client.display} terminal belongs to a different repository")
            address = item.get("address") or item.get("terminal") or item.get("id")
            if not isinstance(address, str) or not TERMINAL_RE.fullmatch(address):
                raise CoclaError("hc_invalid_response", "hc ls returned an invalid local terminal address")
            if isinstance(item_cwd, str):
                target = hc.get(address)
                if not self._is_codex_here({**item, **target}):
                    raise CoclaError("invalid_codex_terminal", f"managed terminal {address} is no longer a live {self.client.display} in {self.broker.repo}")
            candidates.append(address)
        if len(candidates) > 1 or (adopt is not None and candidates and adopt not in candidates):
            raise CoclaError("codex_terminal_conflict", f"managed {self.client.display} terminals: {', '.join(candidates)}")
        if adopt is None:
            return candidates[0] if candidates else None
        if not TERMINAL_RE.fullmatch(adopt):
            raise CoclaError("invalid_codex_terminal", "expected a local terminal address such as t34")
        target = hc.get(adopt)
        if not self._is_codex_here(target):
            raise CoclaError("invalid_codex_terminal", f"terminal must be a live {self.client.display} in the requested repository")
        return adopt

    def _is_codex_here(self, target: dict) -> bool:
        foreground = target.get("foreground") or {}
        status = target.get("status") or {}
        agent = (status.get("app") if isinstance(status, dict) else None) or foreground.get("agent") or foreground.get("name") or target.get("agent")
        cwd = target.get("cwd")
        current_cwd = foreground.get("cwd") or cwd
        return target.get("state") == "live" and agent == self.client.hc_app and all(
            isinstance(path, str) and Path(path).resolve() == self.broker.repo for path in (cwd, current_cwd)
        )

    @staticmethod
    def _worker_terminals(service: CoclaService) -> set[str]:
        """Terminals of every registered worker session, which are never client candidates."""
        try:
            sessions = service._sessions()
        except (CoclaError, OSError):
            return set()
        if not isinstance(sessions, dict):
            return set()
        return {
            record["terminal"] for record in sessions.values()
            if isinstance(record, dict) and isinstance(record.get("terminal"), str)
        }

    @staticmethod
    def _system_env() -> str:
        env = shutil.which("env", path=os.defpath)
        if env is None:
            raise CoclaError("launcher_unavailable", "the system env executable was not found")
        return env

    def _prepare_launch(self, service: CoclaService, attach: bool, reuse_broker: bool) -> str | None:
        running = self._existing_broker()
        if reuse_broker and not running:
            raise CoclaError("broker_not_running", "no active broker; launch without --reuse-broker")
        record = self.prepare_session(service, attach=attach)
        if isinstance(record, dict):
            observation = read_observation(service.root, record)
            details = f'{self.worker.display} {self.broker.session} ({record.get("terminal", "?")})'
            if self.model and self.worker.name != "claude":
                details += f" model={self.model}"
            if observation["state"] == "observed":
                details += f' session={observation["session_id"]}'
                if model := observation.get("status_line", {}).get("model", {}).get("display_name"):
                    details += f" model={model}"
            print(details, file=sys.stderr)
        hc = service.hc
        description = f"Review queue: {self.broker.directory}"
        terminal = None
        if running:
            try:
                matching = [
                    item["address"] for item in hc.observe_terminals()
                    if item.get("state") == "live" and isinstance(item.get("address"), str)
                    and TERMINAL_RE.fullmatch(item["address"])
                    and _broker_target(item) == (self.broker.directory, str(self.broker.repo), self.broker.session)
                ]
                if len(matching) == 1:
                    terminal = matching[0]
            except CoclaError:
                pass
            description += f" (using existing broker{f' {terminal}' if terminal else ''})"
        else:
            terminal = self._start_broker(hc, self._system_env())
            description += f" (broker terminal: {terminal})"
        print(description, file=sys.stderr)
        return terminal

    def _read_binding(self) -> dict | None:
        try:
            binding = read_json(self.broker.binding_file, max_bytes=4096, restrict_permissions=False)
        except CoclaError as exc:
            if exc.code == "not_found":
                return None
            raise
        if any(binding.get(key) != value for key, value in self.broker.binding().items()) or (
            binding.get("schema") == 2 and binding.get("queue") != str(self.broker.directory)
        ):
            raise CoclaError("broker_binding_mismatch", "the broker uses a different queue, repository, session, or state directory")
        return binding

    def _existing_broker(self, *, allow_stopping: bool = False) -> bool:
        started = time.monotonic()
        deadline = started + 2
        # A broker re-executing itself after an upgrade is back within a moment: do not start another.
        while not self.broker.is_running() and self._restarting() and time.monotonic() < started + 15:
            time.sleep(0.1)
        while self.broker.is_running():
            binding = self._read_binding()
            if binding is not None:
                if binding.get("state") == "starting":
                    deadline = started + BROKER_START_TIMEOUT
                if binding.get("state") in {None, "ready"} and not self._stop_pending(binding):
                    return True
                if binding.get("state") == "draining" or self._stop_pending(binding):
                    if allow_stopping:
                        return True
                    raise CoclaError("broker_stopping", f"broker is stopping: {self.broker.directory}")
            if time.monotonic() >= deadline:
                raise CoclaError(
                    "broker_identity_unavailable",
                    f"Broker startup or identity could not be confirmed for {self.broker.directory}. "
                    "Run herdr-cocla status to inspect the queue.",
                )
            time.sleep(0.1)
        return False

    def _stop_pending(self, binding: dict) -> bool:
        instance = binding.get("instance")
        return isinstance(instance, str) and self.broker.stop_file(instance).is_file()

    def _start_broker(self, hc: HcClient, env: str) -> str:
        repo = self.broker.repo
        with TemporaryDirectory(prefix="herdr-cocla-launch-") as directory:
            ready = Path(directory) / "ready.json"
            key = hashlib.sha256(os.fsencode(self.broker.directory)).hexdigest()
            terminal = hc.run_background(repo, [
                env, f"HERDR_COCLA_CONFIG={config_path().resolve()}",
                f"HERDR_COCLA_STATE_DIR={state_dir().resolve()}",
                sys.executable, "-P", "-m", "herdr_cocla", "broker",
                "--directory", str(self.broker.directory),
                "--repo", str(repo), "--session", self.broker.session,
                "--ready-file", str(ready),
            ], label=f"herdr-cocla-broker={key}")
            deadline = time.monotonic() + BROKER_START_TIMEOUT
            while not ready.is_file():
                remaining = deadline - time.monotonic()
                details = {"queue": str(self.broker.directory), "broker_terminal": terminal, "state": "startup_unconfirmed"}
                if remaining <= 0:
                    raise CoclaError("broker_start_timeout", f"broker startup was not confirmed; check herdr-cocla status or hc attach {terminal}",
                                     details=details)
                try:
                    state = hc.get(terminal, timeout=min(5, remaining)).get("state")
                except CoclaError:
                    state = None
                if state == "finished":
                    raise CoclaError("broker_start_failed", f"broker failed to start; check hc attach {terminal}",
                                     details={**details, "state": "stopped"})
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))

        return terminal

    @staticmethod
    def _wait_timeout() -> int:
        try:
            timeout = int(os.environ.get("HERDR_REVIEW_WAIT_SECONDS", "600"))
            if timeout >= 0:
                return timeout
        except ValueError:
            pass
        raise CoclaError("invalid_timeout", "HERDR_REVIEW_WAIT_SECONDS must be a nonnegative integer")

    def submit(
        self, task: str, service_factory: Callable[[], CoclaService] | None = None, *, mode: str = "review",
        after: Callable[[dict], dict] | None = None, wait: bool = True, continue_from: str | None = None,
    ) -> int:
        """Publish a request and wait. With service_factory, start the worker and broker when none is running."""
        if mode not in QUEUE_MODES:
            raise CoclaError("invalid_mode", f"mode must be one of: {', '.join(QUEUE_MODES)}")
        timeout = self._wait_timeout()
        if not task.strip() or len(task.encode("utf-8", errors="surrogatepass")) > 100_000 or "\0" in task:
            raise CoclaError("invalid_task", "task must contain nonblank UTF-8 text of at most 100000 bytes and no NUL")
        if service_factory is not None and not self.broker.is_running():
            self._auto_start(service_factory())
        if not self.broker.inbox.is_dir() or not self.broker.results.is_dir():
            raise CoclaError("queue_unavailable", f"queue not initialized: {self.broker.directory}; start the broker on the host")
        request_id = f"review-{uuid.uuid4().hex}"
        try:
            request = {"id": request_id, "task": task}
            if mode != "review":
                request["mode"] = mode
            if continue_from:
                request["continue_from"] = continue_from
            atomic_json(self.broker.inbox / f"{request_id}.json", request)
        except (OSError, UnicodeError) as exc:
            raise CoclaError("request_write_failed", str(exc)) from exc
        if not wait:
            print(json.dumps({
                "ok": True, "id": request_id, "repo": str(self.broker.repo), "target": self.target,
                "wait": ["herdr-cocla", "wait", str(self.broker.repo), self.target, request_id],
            }, ensure_ascii=False, indent=2))
            return 0
        return self._wait(request_id, timeout, after)

    def _check_capacity(self, service: CoclaService) -> None:
        limit = service.config.max_live_workers
        if not limit:
            return
        live = service.live_sessions()
        if self.broker.session not in live and len(live) >= limit:
            raise CoclaError(
                "capacity", f"{len(live)} workers are live (max_live_workers = {limit}); stop finished ones with"
                " herdr-cocla stop, or raise the limit", details={"live": sorted(live)},
            )

    def cancel(self, service: CoclaService, request_id: str) -> dict:
        """Withdraw a queued request, or cancel the job it became."""
        if not REQUEST_ID.fullmatch(request_id):
            raise CoclaError("invalid_request_id", "invalid request ID")
        name = f"{request_id}.json"
        if (self.broker.results / name).exists():
            return {"ok": True, "id": request_id, "already_completed": True}

        def claimed() -> str | None:
            try:
                return read_json(self.broker.inflight / name, max_bytes=4096).get("job_id")
            except CoclaError:
                return None

        job_id = claimed()
        if job_id is None:
            try:
                (self.broker.inbox / name).unlink()
            except FileNotFoundError:
                job_id = claimed()  # the broker took it meanwhile
                if job_id is None:
                    raise CoclaError("not_found", f"no queued or running request {request_id}") from None
            else:
                job_id = claimed()
                if job_id is None:
                    atomic_json(self.broker.results / name, {
                        "id": request_id, **CoclaError("cancelled", "cancelled before it was sent").envelope(),
                        "failure": classify(result={"status": "cancelled"}),
                    })
                    return {"ok": True, "id": request_id, "withdrawn": True}
        deadline = time.monotonic() + 5
        while True:  # the broker may have claimed it but not yet created the job
            try:
                return {"id": request_id, **service.cancel_job(job_id)}
            except CoclaError:
                if (self.broker.results / name).exists():
                    return {"ok": True, "id": request_id, "already_completed": True}
                if (service.jobs / job_id).exists() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)

    def _auto_start(self, service: CoclaService) -> None:
        self._check_capacity(service)
        deadline = time.monotonic() + BROKER_START_TIMEOUT
        while True:
            try:
                with self._queue_control():
                    if self.broker.is_running():
                        return
                    broker_terminal = self._prepare_launch(service, attach=False, reuse_broker=False)
                break
            except CoclaError as exc:
                # Another submit is starting the same queue; wait for its broker.
                if exc.code != "broker_control_busy" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        print(
            f"Started the {self.worker.display} worker {self.broker.session} and broker {broker_terminal}. "
            f"If the worker waits on a first-run dialog, answer it with: herdr-cocla attach {self.broker.session}",
            file=sys.stderr,
        )

    def wait(self, request_id: str, after: Callable[[dict], dict] | None = None, timeout: int | None = None) -> int:
        if not REQUEST_ID.fullmatch(request_id):
            raise CoclaError("invalid_request_id", "invalid request ID")
        return self._wait(request_id, self._wait_timeout() if timeout is None else timeout, after)

    def request_state(self, request_id: str) -> dict:
        """Where a request without a result is: queued, running, or broker_dead (nobody will answer)."""
        name = f"{request_id}.json"
        queued = (self.broker.inbox / name).exists()
        claim = self.broker.inflight / name
        job_id = None
        try:
            job_id = read_json(claim, max_bytes=4096).get("job_id")
        except CoclaError:
            pass
        if not queued and job_id is None:
            return {"state": "unknown"}
        # A restart or auto-start holds the control lock while no broker runs yet; a broker
        # re-executing itself after an upgrade says "restarting" for that moment.
        if not self.broker.is_running() and not self._control_busy() and not self._restarting():
            return {"state": "broker_dead", "job_id": job_id, "queued": queued}
        return {"state": "running" if job_id else "queued", "job_id": job_id}

    def _wait(self, request_id: str, timeout: int, after: Callable[[dict], dict] | None = None) -> int:
        """Print the reply when it arrives; after (the post-job steps) may extend it first."""
        result = self.broker.results / f"{request_id}.json"
        print(f"Waiting for {request_id}: {result}", file=sys.stderr, flush=True)
        deadline = time.monotonic() + timeout
        next_state_check = time.monotonic()
        try:
            while True:
                try:
                    payload = result.read_text(encoding="utf-8")
                except FileNotFoundError:
                    now = time.monotonic()
                    if now >= deadline or now >= next_state_check:
                        state = self.request_state(request_id)
                        if result.exists():
                            continue
                        if state["state"] == "broker_dead":
                            print(json.dumps({"ok": False, "id": request_id, **state,
                                              "failure": classify("broker_dead")}, ensure_ascii=False, indent=2))
                            if state.get("queued"):
                                hint = ("The request is still queued and runs when a broker serves the queue again"
                                        " (herdr-cocla broker-restart, or the next submit): then wait again."
                                        " Do not submit it again.")
                            else:
                                hint = (f"Its job may have run: herdr-cocla job recover {state.get('job_id')} and"
                                        f" herdr-cocla job get {state.get('job_id')} before deciding to submit again.")
                            print(f"No broker serves {self.broker.directory}. {hint}", file=sys.stderr)
                            return 4
                        next_state_check = now + 10
                        if now >= deadline:
                            print(json.dumps({"ok": False, "id": request_id, **state}, ensure_ascii=False, indent=2))
                            print(f"Still pending. Use wait with ID {request_id}.", file=sys.stderr)
                            return 3
                    time.sleep(0.25)
                else:
                    reply = json.loads(payload)
                    if not isinstance(reply, dict):
                        raise CoclaError("invalid_result", "review result must be a JSON object")
                    if after is not None:
                        reply = after(reply)
                        payload = json.dumps(reply, ensure_ascii=False, indent=2) + "\n"
                    print(payload, end="" if payload.endswith("\n") else "\n")
                    return 0 if reply.get("ok") is True else 1
        except (OSError, ValueError) as exc:
            raise CoclaError("result_read_failed", str(exc)) from exc
        except KeyboardInterrupt:
            print(f"Stopped waiting. Use wait with ID {request_id}.", file=sys.stderr)
            return 130


def restart_all(service: CoclaService, *, timeout: float) -> dict:
    """broker-restart every running broker in the default queue root, so all run the installed code."""
    restarted = []
    root = Path.home() / "herdr-cocla-reviews"
    for queue in sorted(root.iterdir()) if root.is_dir() else []:
        entry = {"queue": str(queue)}
        restarted.append(entry)
        try:
            binding = read_json(queue / ".broker-binding.json", max_bytes=4096, restrict_permissions=False)
            repo, session = Path(binding["repo"]), binding["session"]
            target = next((t for t in TARGETS if session.endswith(f"-{t}")), None)
            if target is None:
                raise CoclaError("unknown_target", f"cannot tell the target of session {session}")
            workflow = ReviewWorkflow(repo, target, directory=queue, session=session, require_repo=False)
            if not workflow.broker.is_running():
                entry["result"] = "not_running"
                continue
            if not repo.is_dir():
                entry["result"] = "repo_missing: use herdr-cocla stop"
                continue
            entry.update(workflow.restart(service, timeout=timeout))
        except (CoclaError, OSError, KeyError, TypeError) as exc:
            entry.update({"ok": False, "error": exc.message if isinstance(exc, CoclaError) else repr(exc)})
    return {"ok": all(entry.get("ok", True) for entry in restarted), "queues": restarted}


def _worker_processes(hc: HcClient, terminal: str) -> dict[int, str]:
    """The worker terminal's processes and their descendants, with their start identity (Linux)."""
    try:
        state = hc.get(terminal)
        roots = {state.get("pid"), (state.get("foreground") or {}).get("pid")} - {None}
        table = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    except (CoclaError, OSError, subprocess.SubprocessError):
        return {}
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        try:
            pid, ppid = (int(field) for field in line.split())
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    found, stack = set(), [pid for pid in roots if isinstance(pid, int)]
    while stack:
        pid = stack.pop()
        if pid not in found:
            found.add(pid)
            stack.extend(children.get(pid, []))
    return {pid: identity for pid in found if (identity := process_instance(pid))}


def _end_leftovers(processes: dict[int, str], grace: float = 5) -> list[int]:
    """SIGTERM, then SIGKILL, the noted processes still alive after the terminal was killed.

    A process is touched only while its start identity still matches, so a reused PID is safe.
    """
    def alive() -> list[int]:
        return [pid for pid, identity in processes.items() if process_instance(pid) == identity]

    deadline = time.monotonic() + 2
    while alive() and time.monotonic() < deadline:
        time.sleep(0.1)  # give hc kill a moment to take the whole tree down
    leftovers = alive()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in alive():
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + grace
        while alive() and time.monotonic() < deadline:
            time.sleep(0.1)
    return leftovers


def cleanup_queues(retention_days: int) -> list[str]:
    """Remove idle queues whose repository has been gone a day, or untouched for retention_days.

    A queue is skipped while its control lock is held (a broker starting or restarting) or a
    broker runs. It is renamed away before it is checked again and removed, so a request
    written meanwhile is either seen (and the queue put back) or lands in a fresh queue.
    """
    import fcntl

    root = Path.home() / "herdr-cocla-reviews"
    now = time.time()
    removed = []
    for queue in sorted(root.iterdir()) if root.is_dir() else []:
        if queue.is_symlink() or not queue.is_dir() or queue.name.startswith("."):
            continue
        if not (queue / ".broker-binding.json").is_file() and not (queue / "requests").is_dir():
            continue  # not a queue
        try:
            binding = read_json(queue / ".broker-binding.json", max_bytes=4096, restrict_permissions=False)
        except CoclaError:
            binding = {}
        repo = binding.get("repo") if isinstance(binding.get("repo"), str) else None
        try:
            control = os.open(queue / ".control.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # a broker is being started or restarted
            if ReviewBroker(queue, Path(repo or queue), "cleanup", require_repo=False).is_running():
                continue
            if _count(queue / "requests") or _count(queue / "inflight"):
                continue  # someone still waits on these
            newest = max((path.lstat().st_mtime for path in queue.rglob("*")), default=queue.lstat().st_mtime)
            age = now - newest
            if not ((repo and not Path(repo).is_dir() and age > 86400) or age > retention_days * 86400):
                continue
            doomed = root / f".removing-{queue.name}-{uuid.uuid4().hex}"
            queue.rename(doomed)
            if _count(doomed / "requests") or _count(doomed / "inflight"):
                if not queue.exists():
                    doomed.rename(queue)  # a request arrived just now
                continue
            shutil.rmtree(doomed)
            removed.append(queue.name)
        finally:
            os.close(control)
    return removed


def _count(directory: Path) -> int:
    try:
        return sum(1 for _ in directory.iterdir())
    except OSError:
        return 0
