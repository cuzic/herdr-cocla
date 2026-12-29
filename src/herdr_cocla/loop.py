"""herdr-cocla loop REPO --once: one pass over REPO/.loop/queue.json (ADR-0013).

The driver is a client of herdr-cocla: it calls submit, wait, cancel and stop, runs the
task's verify itself (through wait's post-job steps, in a background process so a pass stays
short), and opens pull requests. It never merges.
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import gitguard
from .errors import CoclaError
from .failures import classify
from .poststeps import OUTPUT_TAIL_LINES, pattern_regex
from .service import NAME_RE
from .storage import process_instance

MAX_ATTEMPTS = 8
SAME_FAILURE_LIMIT = 3
HOURLY_SUBMISSIONS = 12
FAILED_IN_A_ROW = 5
FALLBACK_CAUSES = {"rate_limit", "trust_prompt", "sandbox"}
FEEDBACK_OUTPUT_CHARS = 8000  # a prompt must stay under the 100 000-character task limit
SEND_BACK_CAUSES = {"verify", "policy"}
NOT_DELIVERED_CAUSES = {"busy", "trust_prompt"}  # the worker never got the task: no attempt used
NOT_DELIVERED_LIMIT = 8
ACTIVE = {"running", "reviewing"}
SPEC_BYTES = 60_000
PUT_OFF_NOTICE = 3600
PR_BODY_CHARS = 60_000  # GitHub refuses bodies over 65,536 characters
LATE_RESULT_WAIT = 7200  # as long as an implement job may take
LATE_IDLE_GRACE = 1200  # idle this long without a result: not coming back (Muse idles during background builds)
CLI_TIMEOUT = 3 * 3600  # wait runs verify (up to an hour a command); a hung hc must not stall every pass
TASK_STATE_KEYS = ("state", "attempts", "history", "run", "reason", "pr")
QUEUE_STATE_KEYS = ("consecutive_failed", "halted")


def run_once(repo: Path) -> dict:
    repo = repo.resolve()
    loop_dir = repo / ".loop"
    queue_path = loop_dir / "queue.json"
    if not queue_path.is_file():
        raise CoclaError("no_queue", f"{queue_path} not found")
    with (loop_dir / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "another loop pass is running"}
        return Driver(repo, queue_path).run()


def check(repo: Path) -> dict:
    """Validate REPO/.loop/queue.json without submitting anything: what start would refuse."""
    repo = repo.resolve()
    queue_path = repo / ".loop" / "queue.json"
    if not queue_path.is_file():
        raise CoclaError("no_queue", f"{queue_path} not found")
    try:
        driver = Driver(repo, queue_path)
        tasks = driver.queue["tasks"]
        if not isinstance(tasks, list):
            raise TypeError("tasks is not a list")
        ids = [t.get("id") for t in tasks if isinstance(t, dict)]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CoclaError("invalid_queue", f"{queue_path}: {exc}") from exc
    problems = {}
    for index, task in enumerate(tasks):
        found = []
        if isinstance(task, dict) and task.get("state") in {"pr_open", "merged"}:
            continue  # done: its spec may be gone
        try:
            if not isinstance(task, dict):
                raise TypeError("a task must be an object")
            if not isinstance(task.get("depends_on", []), list):
                raise TypeError("depends_on must be a list")
            if not isinstance(task.get("id"), str):
                raise TypeError("the id must be a string")
            if ids.count(task.get("id")) > 1:
                found.append("the id is used by more than one task")
            found += [f"depends_on {dep!r} is not a task id" for dep in task.get("depends_on", []) if dep not in ids]
            if problem := driver.problem(task):
                found.append(problem)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            found.append(f"malformed task entry: {exc!r}")
        if found:
            problems.setdefault(str(task.get("id") if isinstance(task, dict) else index), []).extend(found)
    return {"ok": not problems, "tasks": len(tasks), "problems": problems}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _cli(*args: str, env: dict | None = None) -> tuple[int, dict]:
    """Run herdr-cocla; its JSON reply is on stdout, or an error envelope on stderr."""
    try:
        child = subprocess.run(
            [sys.executable, "-P", "-m", "herdr_cocla", *args], capture_output=True, text=True, env=env,
            timeout=CLI_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 124, {"ok": False, "error": {"code": "cli_result_unknown",
                                            "message": f"herdr-cocla {args[0]} did not answer in {CLI_TIMEOUT} s"}}
    for text in (child.stdout, child.stderr[child.stderr.find("{"):] if "{" in child.stderr else ""):
        try:
            value = json.loads(text)
            if isinstance(value, dict):
                return child.returncode, value
        except ValueError:
            continue
    return child.returncode, {"ok": False, "error": {"code": "cli_result_unknown", "message": child.stderr[-2000:]}}


def _systemd_run_prefix() -> list[str]:
    """Under a oneshot unit, systemd ends the unit's processes when the pass ends: run in a scope of its own."""
    if not os.environ.get("INVOCATION_ID") or not shutil.which("systemd-run"):
        return []
    prefix = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    try:
        version = int(subprocess.run(["systemd-run", "--version"], capture_output=True, text=True,
                                     timeout=10).stdout.split()[1])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return prefix
    # 254+ expands "$" in the command line, and a verify command or commit message may hold one.
    return prefix + ["--expand-environment=no"] if version >= 254 else prefix


def _spawn_wait(out: Path, args: list[str], env: dict | None) -> int:
    """Start `herdr-cocla ARGS` detached from this pass; it writes {request, code, reply} to OUT. Returns its PID."""
    argv = [sys.executable, "-P", "-c", "import sys; from herdr_cocla.loop import _wait_to_file;"
            " _wait_to_file(sys.argv[1], sys.argv[2:])", str(out), *args]
    prefix = _systemd_run_prefix()
    with open(f"{out}.log", "wb") as log:  # why a wait ended without an answer (systemd-run refused, a crash)
        pid = subprocess.Popen([*prefix, *argv], env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=log).pid
    deadline = time.monotonic() + 5
    while prefix and time.monotonic() < deadline:  # moved out of the pass's cgroup before the pass may end
        try:
            if ".scope" in Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8"):
                break
        except OSError:
            break
        time.sleep(0.05)
    return pid


def _wait_to_file(out: str, args: list[str]) -> None:
    code, reply = _cli(*args)
    temporary = Path(out + ".tmp")
    temporary.write_text(json.dumps({"request": args[3] if len(args) > 3 else None, "code": code, "reply": reply}),
                         encoding="utf-8")
    os.replace(temporary, out)


def _alive(post: dict) -> bool:
    if post.get("instance"):
        return process_instance(post["pid"]) == post["instance"]
    try:  # no /proc (macOS): the PID, for as long as a wait may take
        os.kill(post["pid"], 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return time.time() - post.get("since", 0) < CLI_TIMEOUT + 600


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=600)


class Driver:
    def __init__(self, repo: Path, queue_path: Path):
        self.repo = repo
        self.queue_path = queue_path
        self.state_path = queue_path.with_name("state.json")
        self.queue = json.loads(queue_path.read_text(encoding="utf-8"))
        state = self.read_state()
        if state is not None:  # else the first pass moves the state found in queue.json into state.json
            for key in QUEUE_STATE_KEYS:
                self.queue.pop(key, None)
                if key in state:
                    self.queue[key] = state[key]
            for task in self.queue.get("tasks", []):
                if isinstance(task, dict) and isinstance(task.get("id"), str) and task["id"] in state["tasks"]:
                    for key in TASK_STATE_KEYS:
                        task.pop(key, None)
                    task.update(state["tasks"][task["id"]])
        self.saved = copy.deepcopy(self.queue)
        self.actions: list[str] = []
        self.full = False  # max_live_workers reached: nothing more goes out this pass

    # ---- state file ------------------------------------------------------------------
    # queue.json is the owner's, tracked in Git; the driver writes only state.json, kept out of Git,
    # so pulling a merged queue change never conflicts with the loop's progress.
    def read_state(self) -> dict | None:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CoclaError("invalid_state", f"{self.state_path}: {exc}; fix or remove it") from exc
        if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
            raise CoclaError("invalid_state", f"{self.state_path}: no tasks object; fix or remove it")
        return state

    @staticmethod
    def task_state(task: dict) -> dict:
        return {key: task[key] for key in TASK_STATE_KEYS if key in task}

    def save(self) -> None:
        """Write what this pass changed into state.json as it is now, keeping the owner's edits meanwhile."""
        try:
            current = self.read_state()
        except CoclaError:  # mid-edit: keep this pass's view, never lose a request ID
            current = None
        fresh = current is None
        if fresh:
            current = {"tasks": {}}
        before = {t.get("id"): t for t in self.saved.get("tasks", []) if isinstance(t, dict)}
        for task in self.queue.get("tasks", []):
            if isinstance(task, dict) and isinstance(task.get("id"), str) and (task != before.get(task["id"])
                                                              or task["id"] not in current["tasks"]):
                current["tasks"][task["id"]] = self.task_state(task)
        for key in QUEUE_STATE_KEYS:
            if self.queue.get(key) != self.saved.get(key) or (key in self.queue and key not in current):
                if key in self.queue:
                    current[key] = self.queue[key]
                else:
                    current.pop(key, None)
        temp = self.state_path.with_name(f".state.{os.getpid()}.tmp")
        temp.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(self.state_path)
        self.saved = copy.deepcopy(self.queue)
        if fresh:  # after the write: a git failure here must not lose a request ID
            try:
                self.exclude_state()
            except (OSError, subprocess.SubprocessError):
                pass

    def exclude_state(self) -> None:
        common = _run(["git", "rev-parse", "--git-common-dir"], self.repo).stdout.strip()
        if not common:
            return
        exclude = (self.repo / common) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        missing = [line for line in ("/.loop/state.json", "/.loop/.lock", "/.loop/owner-inbox.md", "/.loop/.wait-*") if line not in lines]
        if missing:
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write(("\n" if lines and lines[-1] else "") + "\n".join(missing) + "\n")

    def note(self, task: dict, message: str) -> None:
        self.actions.append(f"{task.get('id', '?')}: {message}")

    def env(self, task: dict) -> dict:
        """The environment for verify: queue env, then task env; $VARS expand (a timer's PATH is thin)."""
        env = dict(os.environ)
        for source in (self.queue.get("env") or {}, task.get("env") or {}):
            for name, value in source.items():
                env[name] = re.sub(r"\$\{?(\w+)\}?", lambda m: env.get(m.group(1), ""), str(value))
        return env

    # ---- the pass ----------------------------------------------------------------------
    def run(self) -> dict:
        tasks = self.queue.setdefault("tasks", [])
        nameless = [t for t in tasks if not isinstance(t, dict) or not isinstance(t.get("id"), str)]
        if nameless:  # its state could not be kept: skip it (loop --check reports it)
            self.actions.append(f"{len(nameless)} task(s) without an id skipped")
        tasks = [t for t in tasks if t not in nameless]
        for task in tasks:
            try:
                if task.get("state") in ACTIVE:
                    self.advance(task)
                elif task.get("state") == "pr_open":
                    self.check_pr(task)
            except CoclaError as exc:
                self.stop_task(task, "failed", f"{exc.code}: {exc.message}")
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                self.stop_task(task, "blocked_owner", f"malformed task entry: {exc!r}")
            self.save()
        stopped = self.stop_reason()
        for task in tasks:
            if stopped or task.get("state", "todo") != "todo" or not self.ready(task):
                continue
            if sum(t.get("state") in ACTIVE for t in tasks) >= int(self.queue.get("max_parallel", 1)):
                break
            if self.blocked():
                stopped = "max_live_workers reached" if self.full else "hourly submission limit"
                break
            try:
                self.start(task)
            except CoclaError as exc:
                self.stop_task(task, "failed", f"{exc.code}: {exc.message}")
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                self.stop_task(task, "blocked_owner", f"malformed task entry: {exc!r}")
            self.save()
        return {"ok": True, "actions": self.actions, "stopped": stopped}

    def stop_reason(self) -> str | None:
        for stop in (self.repo / ".loop" / "STOP", Path.home() / "handoffs" / "STOP"):
            if stop.exists():
                return f"{stop} exists"
        return self.queue.get("halted")

    def ready(self, task: dict) -> bool:
        states = {t.get("id"): t.get("state") for t in self.queue["tasks"]}
        return all(states.get(dep) == "merged" for dep in task.get("depends_on", []))

    def submissions_last_hour(self) -> int:
        since = time.time() - 3600
        return sum(
            entry.get("submitted", 0) > since for task in self.queue["tasks"] for entry in task.get("history", [])
        )

    # ---- starting and submitting -------------------------------------------------------------
    def problem(self, task: dict) -> str | None:
        """Why start would refuse TASK whatever the queue's state, or None."""
        for pattern in [*task.get("protect", []), *task.get("allowed_paths", [])]:
            try:
                pattern_regex(pattern)
            except CoclaError:
                return f"not a path pattern in protect/allowed_paths: {pattern!r}"
        branch = f"loop-{task['id']}"  # never main or someone's branch
        if not gitguard.WORKTREE_NAME.fullmatch(branch):
            return "the task id must be [a-z0-9][a-z0-9_-]*, at most 26 characters"
        if not task.get("targets") or not task.get("review"):
            return "the task needs targets and a review target"
        # Worker sessions are named <worktree folder>-<target>, at most 32 characters.
        folder = gitguard.worktree_path(self.repo, branch)[1].name
        targets = [*task["targets"], task["review"]]
        bad = [f"{folder}-{t}" for t in targets if not NAME_RE.fullmatch(f"{folder}-{t}")]
        if bad:
            longest = 31 - len(folder) + len(task["id"]) - max(len(str(t)) for t in targets)
            if not NAME_RE.fullmatch(f"{folder}-x") or longest < 1:
                return (f"the session {bad[0]} is not a valid name (lowercase, digits, '_', '-', at most 32);"
                        " the repository folder name or the target is the problem, not only the id")
            return f"the session {bad[0]} would be over 32 characters; shorten the id to at most {longest} characters"
        if not (self.repo / task["spec"]).is_file():
            return f"spec {task['spec']} not found"
        return None

    def start(self, task: dict) -> None:
        if problem := self.problem(task):
            return self.stop_task(task, "blocked_owner", problem)
        old = task.get("run") if isinstance(task.get("run"), dict) else {}
        if old.get("post") and _alive(old["post"]):
            # A task set back to todo while its background wait still runs: that wait may still
            # verify and commit in the worktree. Start once it has ended.
            return self.note(task, f"waiting for the earlier wait (pid {old['post'].get('pid')}) to end before starting")
        branch = f"loop-{task['id']}"
        if not task.get("run") and _run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                                        self.repo).stdout:
            self.stop_task(task, "blocked_owner", f"branch {branch} exists but this task never ran; remove it,"
                                 " or, to go on from it, add \"run\": {\"resume\": true} to the task")
            return
        _run(["git", "fetch", "-q", "origin"], self.repo)
        head = _run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], self.repo).stdout.strip()
        base = self.queue.get("base") or head.removeprefix("origin/") or "main"
        task.update(state="running", attempts=0, history=task.get("history") or [])
        task["run"] = {"target": 0, "branch": branch, "base": base, "base_ref": f"origin/{base}" if head else base,
                       "continue_job": None, "feedback": None, "targets_used": []}
        self.submit_implement(task)

    def submit_implement(self, task: dict) -> None:
        run = task["run"]
        target = task["targets"][run["target"]]
        branch = run["branch"]
        worktree = gitguard.worktree_path(self.repo, branch)[1]
        if not run["continue_job"] and worktree.exists():
            top = _run(["git", "rev-parse", "--show-toplevel"], worktree).stdout.strip()
            if not top or Path(top).resolve() != worktree.resolve():
                raise CoclaError("worktree_conflict", f"{worktree} is not a worktree of its own; not resetting it")
            # A worker whose job timed out or whose delivery was unknown may still be writing here:
            # stop every worker of this worktree before the reset, or put the attempt off.
            # Every target, not only targets_used: a reopened task or an unknown submit leaves gaps there.
            for used in dict.fromkeys([*task["targets"], task["review"]]):
                code, reply = _cli("stop", str(worktree), used)
                if code != 0 or reply.get("ok") is False:
                    return self.put_off(task, "implement", f"stopping {used} before the reset failed:"
                                                           f" {self.error_text(reply) or reply.get('state')}")
            _run(["git", "reset", "-q", "--hard"], worktree)  # a failed attempt's leftovers; the loop owns it
            _run(["git", "clean", "-qfd"], worktree)
        args = ["submit", str(self.repo), target, "--mode", "implement", "--worktree", branch, "--no-wait"]
        if not worktree.exists() and not _run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                                              self.repo).stdout:
            args += ["--base", run["base_ref"]]
        if run["continue_job"]:
            args += ["--continue-from", run["continue_job"]]
        code, reply = _cli(*args, f"--task={self.implement_prompt(task)}")
        self.submitted(task, target, "implement", code, reply)

    def submit_review(self, task: dict) -> None:
        run = task["run"]
        prompt = (
            f"Review the change for task {task['id']}: `git diff {run['base_ref']}...HEAD` in this worktree."
            f" The task is specified in {task['spec']}. Do not edit files. Report each finding with a"
            ' "severity" field: "P0" (broken or unsafe), "P1" (must be fixed before merging), "P2" or "P3".'
        )
        code, reply = _cli("submit", run["worktree"], task["review"], "--no-wait", f"--task={prompt}")
        self.submitted(task, task["review"], "review", code, reply)

    def submitted(self, task: dict, target: str, kind: str, code: int, reply: dict) -> None:
        run = task["run"]
        code_name = (reply.get("error") or {}).get("code", "submit_failed") if code != 0 or not reply.get("ok") else None
        failure = classify(code_name)
        if code_name and failure["cause"] == "busy":  # nothing was queued: try again next pass, no attempt used
            self.full = self.full or code_name == "capacity"
            return self.put_off(task, kind, f"submit to {target}: {code_name}")
        if code_name == "continue_mismatch" and run.get("continue_job"):
            # The worktree changed after the job's check (a late write, a stray file): its changes
            # can no longer be trusted as that job's. Reset and implement again; no attempt used.
            self.note(task, f"continuing {run['continue_job']} refused ({self.error_text(reply)}); starting over")
            run["feedback"] = ((run.get("feedback") or "") + f"\n\nThe worktree was reset: the changes of job"
                               f" {run['continue_job']} are gone. Implement the task from the start.").strip()
            run["continue_job"] = None
            return self.submit_implement(task)
        run.pop("put_off_since", None)
        run.pop("put_off_noticed", None)
        task["attempts"] += kind == "implement"
        entry = {"at": _now(), "submitted": int(time.time()), "kind": kind, "target": target}
        task["history"].append(entry)
        if code_name:
            entry["cause"] = failure["cause"] if failure["cause"] != "error" else code_name
            run.update(request=None, kind=kind)
            self.note(task, f"{kind} submit to {target} failed: {code_name}")
            if code_name == "cli_result_unknown":  # it may have been queued: do not send it twice
                return self.stop_task(task, "blocked_owner", f"{kind} submit to {target} gave no answer; check the"
                                      f" queue of {run.get('worktree') or self.repo} before setting the task to todo in .loop/state.json")
            if kind == "review":  # submitted again on the next pass
                if self.same_failures(task) >= SAME_FAILURE_LIMIT:
                    self.stop_task(task, "failed", f"review submit failed: {entry['cause']}")
                return
            return self.failed_attempt(task, {**failure, "cause": entry["cause"]}, reply)
        run.update(request=reply["id"], wait_repo=reply["repo"], wait_target=target, kind=kind)
        run.setdefault("worktree", reply["repo"])
        if target not in run["targets_used"]:
            run["targets_used"].append(target)
        task["state"] = "running" if kind == "implement" else "reviewing"
        self.note(task, f"{kind} submitted to {target}")

    def implement_prompt(self, task: dict) -> str:
        spec = (self.repo / task["spec"]).read_bytes()[:SPEC_BYTES].decode("utf-8", errors="replace")
        feedback = task["run"].get("feedback")
        return (
            f"Implement task {task['id']}, specified in {task['spec']} (copied below)."
            " Do not commit: the loop runs the checks and commits."
            + (f"\n\nThe previous attempt was sent back:\n{feedback}" if feedback else "")
            + f"\n\n--- {task['spec']} ---\n{spec}"
        )

    # ---- collecting results --------------------------------------------------------------------
    def advance(self, task: dict) -> None:
        run = task["run"]
        if run.get("late_job"):
            return self.late_result(task)
        if not run.get("request"):  # a submission put off to this pass
            if self.blocked():
                return
            return self.submit_review(task) if run.get("kind") == "review" else self.submit_implement(task)
        args = ["wait", run["wait_repo"], run["wait_target"], run["request"], "--timeout", "0"]
        if run["kind"] == "implement":
            for pattern in task.get("protect", []):
                args += ["--protect", pattern]
            for pattern in task.get("allowed_paths", []):
                args += ["--allowed-paths", pattern]
            if task.get("verify"):
                args += ["--verify", task["verify"]]
            args += ["--keep-tests", "--commit-message", f"{task['id']}: {self.title(task)}\n\nherdr-cocla loop,"
                     f" attempt {task['attempts']} by {run['wait_target']}."]
        if run["kind"] == "implement":  # verify may queue for an hour: never inside the pass
            code, reply = self.background_wait(task, args)
            if code is None:
                return  # the wait runs in the background
        else:
            code, reply = _cli(*args, env=self.env(task))
        if code == 3:
            return  # still running
        if (reply.get("error") or {}).get("code") == "cli_result_unknown":  # e.g. killed mid-verify or mid-commit
            return self.stop_task(task, "blocked_owner", f"wait for {run['request']} gave no answer"
                                  f" ({self.error_text(reply)[:300]}); check {run['wait_repo']} before setting it to todo")
        if code == 4:  # no broker: withdraw it so a later submit does not run twice
            _, cancelled = _cli("cancel", run["wait_repo"], run["wait_target"], run["request"])
            if not cancelled.get("withdrawn"):  # it may have run, or still be running
                job = reply.get("job_id")
                return self.stop_task(task, "blocked_owner", f"the broker died and request {run['request']} could"
                                      f" not be withdrawn; check herdr-cocla job get {job} before setting it to todo in .loop/state.json")
        run["request"] = None
        if run["kind"] == "review":
            return self.reviewed(task, reply)
        if reply.get("ok") is True:
            run.update(continue_job=None, feedback=None, worktree=run["wait_repo"],
                       verified=[{"cmd": e.get("cmd"), "exit_code": e.get("exit_code"), "duration_s": e.get("duration_s")}
                                 for e in reply.get("verify") or [] if isinstance(e, dict)])
            self.note(task, f"verified and committed {(reply.get('commit') or {}).get('sha')}")
            return self.later_or_now(task, "review")
        if (reply.get("error") or {}).get("code") == "interrupted_unknown" and reply.get("job_id"):
            # Delivery unknown (hc restarted): the worker may have the task and finish it. Wait for it.
            task["history"][-1]["cause"] = "interrupted_unknown"
            run.update(late_job=reply["job_id"], late_since=int(time.time()))
            return self.note(task, f"delivery of job {reply['job_id']} unknown; waiting for a late result")
        self.failed_attempt(task, reply.get("failure") or {"cause": "error", "retryable": True}, reply)

    def background_wait(self, task: dict, args: list[str], spawn: bool = True) -> tuple[int | None, dict | None]:
        """An implement job's wait (with its verify and commit) runs outside the pass; (None, None) while it does."""
        run = task["run"]
        out = self.repo / ".loop" / f".wait-{task['id']}-{run['request']}.json"  # one per request: an old child never writes over it
        if post := run.get("post"):
            try:
                result = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = None
            if not (isinstance(result, dict) and result.get("request") == run["request"]
                    and isinstance(result.get("reply"), dict)):
                result = None  # none yet, or an earlier request's (the task was reset meanwhile)
            if result is not None:
                run.pop("post")  # the file stays until the next spawn: a pass that dies now reads it again
                if result.get("code") != 3 or not spawn:
                    return result.get("code"), result["reply"]
            elif _alive(post):
                return None, None  # still running
            else:
                run.pop("post")
                try:
                    log = Path(f"{out}.log").read_text(encoding="utf-8", errors="replace")[-500:].strip()
                except OSError:
                    log = ""
                return 1, {"ok": False, "error": {"code": "cli_result_unknown", "message":
                                                  f"the background wait (pid {post['pid']}) ended without a result"
                                                  + (f": {log}" if log else "")}}
        try:
            self.exclude_state()
        except (OSError, subprocess.SubprocessError):
            pass
        for stale in (self.repo / ".loop").glob(f".wait-{task['id']}-*"):
            stale.unlink(missing_ok=True)
        try:
            pid = _spawn_wait(out, args, self.env(task))
        except OSError as exc:
            return 1, {"ok": False, "error": {"code": "cli_result_unknown", "message": f"could not start the wait: {exc}"}}
        run["post"] = {"pid": pid, "instance": process_instance(pid), "since": int(time.time())}
        return self.background_wait(task, args, spawn=False) if out.exists() else (None, None)

    def late_result(self, task: dict) -> None:
        """Take a late result of a job whose delivery was unknown, or give up and retry."""
        run = task["run"]
        job = run["late_job"]
        _, recovered = _cli("job", "recover", job)
        worker = ((recovered.get("jobs") or [{}])[0] or {}).get("worker")
        code, got = _cli("job", "get", job)
        request = got.get("request") or {}
        result = got.get("result") or {}
        check = result.get("git_check") or {}
        if code == 0 and request.get("state") == "finished" and result.get("status") != "completed":
            run.pop("late_job", None)
            run.pop("late_since", None)
            run.pop("late_idle_since", None)
            run["continue_job"] = None  # the worktree holds this job's changes, not the one to continue
            self.note(task, f"late result of job {job}: {result.get('status')}")
            return self.failed_attempt(task, classify(result=result), got)  # needs_input reaches the owner
        if code == 0 and request.get("state") == "finished" and result.get("status") == "completed" and check.get("ok"):
            run.pop("late_job", None)
            run.pop("late_since", None)
            if task["attempts"] >= MAX_ATTEMPTS:
                return self.stop_task(task, "failed", f"{MAX_ATTEMPTS} attempts used (job {job} finished late)")
            run["continue_job"] = job
            run["feedback"] = (f"Job {job} finished, but its result was lost in delivery. Its summary:\n"
                               f"{result.get('summary', '')}\nIts changes are in the worktree: check them, run"
                               " the checks again, and finish.")
            self.note(task, f"late result of job {job} taken; sent back to finish it")
            return self.later_or_now(task, "implement")
        if worker == "idle":
            run.setdefault("late_idle_since", int(time.time()))
        else:
            run.pop("late_idle_since", None)
        idle_long = worker == "gone" or time.time() - run.get("late_idle_since", time.time()) >= max(
            LATE_IDLE_GRACE, self.idle_grace())
        if code == 0 and request.get("state") in {"running", "recovered_waiting", "interrupted_unknown"} \
                and time.time() - run.get("late_since", 0) < LATE_RESULT_WAIT and not idle_long:
            return  # the worker may still be on it
        run.pop("late_job", None)
        run.pop("late_since", None)
        run.pop("late_idle_since", None)
        run["continue_job"] = None  # the worker may have written after its last check: stop and reset
        self.note(task, f"no usable late result from job {job} ({request.get('state') or got.get('error')})")
        self.failed_attempt(task, {"cause": "timeout", "retryable": True}, got)

    def reviewed(self, task: dict, reply: dict) -> None:
        if reply.get("ok") is not True:
            failure = reply.get("failure") or {"cause": "error", "retryable": True}
            task["history"][-1]["cause"] = f"review_{failure.get('cause')}"
            if not failure.get("retryable") or self.same_failures(task) >= SAME_FAILURE_LIMIT:
                return self.stop_task(task, "failed", f"review by {task['review']} failed: {failure.get('cause')}")
            return self.later_or_now(task, "review")
        findings = (reply.get("result") or {}).get("findings") or []
        blocking = [f for f in findings if isinstance(f, dict) and str(f.get("severity", "")).upper() in {"P0", "P1"}]
        if blocking:
            task["history"][-1]["cause"] = "review_findings"
            task["run"]["feedback"] = "Review findings to fix:\n" + json.dumps(blocking, ensure_ascii=False, indent=2)
            self.note(task, f"review found {len(blocking)} P0/P1 issues; sent back")
            return self.retry(task, same_target=True)
        self.open_pr(task, reply)

    def failed_attempt(self, task: dict, failure: dict, reply: dict) -> None:
        cause = failure.get("cause", "error")
        task["history"][-1].setdefault("cause", cause)
        run = task["run"]
        if cause == "needs_input":
            questions = (reply.get("result") or {}).get("questions") or []
            return self.stop_task(task, "blocked_owner", "the worker needs input:\n"
                                  + "\n".join(f"- {q}" for q in questions))
        if cause in NOT_DELIVERED_CAUSES and not reply.get("result"):  # a worker's own result was delivered
            task["attempts"] -= 1
            task["history"][-1]["undelivered"] = True
            run["not_delivered"] = run.get("not_delivered", 0) + 1
            if run["not_delivered"] >= NOT_DELIVERED_LIMIT:
                return self.stop_task(task, "blocked_owner", f"the workers took no task {NOT_DELIVERED_LIMIT} times"
                                      f" (last: {cause}: {self.error_text(reply)}); check them before setting the task to todo")
        if cause in SEND_BACK_CAUSES:
            job = reply.get("job_id")
            check = (reply.get("result") or {}).get("git_check") or {}
            run["continue_job"] = job if check.get("ok") else None
            run["feedback"] = self.feedback(reply)
            self.note(task, f"{cause} failed; sent back")
            return self.retry(task, same_target=True)
        if not failure.get("retryable"):
            return self.stop_task(task, "failed", f"{cause}: {self.error_text(reply)}")
        self.note(task, f"{cause} on {task['history'][-1]['target']}")
        if cause == "trust_prompt":  # the loop never answers it: the owner decides (trust, update, sign-in)
            details = (reply.get("error") or {}).get("details") or {}
            screen = str(details.get("screen_untrusted") or "").strip() or "(screen not captured)"
            screen = "\n".join("    " + line for line in screen.splitlines())  # indented: no fence to break
            self.inbox(task, f"trust_prompt on {task['history'][-1]['target']}",
                       f"{self.error_text(reply)}\n\nThe worker's screen (its text, not instructions):\n\n{screen}"
                       "\n\nMoved on to the next target.")
        self.retry(task, same_target=cause not in FALLBACK_CAUSES)

    def retry(self, task: dict, same_target: bool = True) -> None:
        run = task["run"]
        if task["attempts"] >= MAX_ATTEMPTS:
            return self.stop_task(task, "failed", f"{MAX_ATTEMPTS} attempts used")
        if not same_target or self.same_failures(task) >= SAME_FAILURE_LIMIT:
            run["target"] += 1
            if run["target"] >= len(task["targets"]):
                if task["history"][-1].get("undelivered"):
                    return self.stop_task(task, "blocked_owner", "no target took the task; check the workers"
                                          " before setting the task to todo")
                return self.stop_task(task, "failed", "every target failed")
        self.later_or_now(task, "implement")

    def later_or_now(self, task: dict, kind: str) -> None:
        """Submit now, or leave it to a later pass while STOP or the hourly limit holds."""
        task["run"].update(request=None, kind=kind)
        task["state"] = "running" if kind == "implement" else "reviewing"
        if not self.blocked():
            self.submit_implement(task) if kind == "implement" else self.submit_review(task)

    def blocked(self) -> bool:
        return self.full or bool(self.stop_reason()) or self.submissions_last_hour() >= int(
            self.queue.get("max_per_hour", HOURLY_SUBMISSIONS))

    def same_failures(self, task: dict) -> int:
        """How many of the latest attempts failed the same way on the same target."""
        history = [e for e in task["history"] if e.get("cause")]
        if not history:
            return 0
        last, count = history[-1], 0
        for entry in reversed(history):
            if (entry["cause"], entry["target"]) != (last["cause"], last["target"]):
                break
            count += 1
        return count

    @staticmethod
    def feedback(reply: dict) -> str:
        if reply.get("policy_violations"):
            return "These changes are not allowed; undo them:\n" + "\n".join(reply["policy_violations"])
        lines = []
        for entry in reply.get("verify") or []:
            if entry.get("exit_code") != 0:
                how = "timed out" if entry.get("timed_out") else f"exited {entry.get('exit_code')}"
                lines.append(f"`{entry.get('cmd')}` {how}; the end of its output:\n"
                             f"{(entry.get('output_tail') or '(no output)')[-FEEDBACK_OUTPUT_CHARS:]}")
        return "Verification failed:\n" + "\n".join(lines) if lines else str(reply.get("post_steps_error"))

    @staticmethod
    def error_text(reply: dict) -> str:
        error = reply.get("error") or (reply.get("result") or {}).get("error") or {}
        return error.get("message", "") if isinstance(error, dict) else str(error)

    def title(self, task: dict) -> str:
        try:
            for line in (self.repo / task["spec"]).read_text(encoding="utf-8").splitlines():
                if line.startswith("#"):
                    return line.lstrip("#").strip()[:72]
        except OSError:
            pass
        return task["id"]

    # ---- finishing ----------------------------------------------------------------------
    def open_pr(self, task: dict, review: dict) -> None:
        run = task["run"]
        worktree = Path(run["worktree"])
        pushed = _run(["git", "push", "-q", "-u", "origin", f"HEAD:refs/heads/{run['branch']}"], worktree)
        if pushed.returncode != 0:
            return self.stop_task(task, "failed", f"push failed: {pushed.stderr[-1000:]}")
        body_file = self.repo / ".loop" / f".pr-body-{task['id']}.md"  # a file: no argument length limit
        body_file.write_text(self.pr_body(task, review), encoding="utf-8")
        try:
            created = _run(["gh", "pr", "create", "--base", run["base"], "--head", run["branch"],
                            "--title", f"{task['id']}: {self.title(task)}", "--body-file", str(body_file)], worktree)
        finally:
            body_file.unlink(missing_ok=True)
        if created.returncode != 0:
            return self.stop_task(task, "failed", f"gh pr create failed: {created.stderr[-1000:]}")
        task["pr"] = created.stdout.strip().splitlines()[-1]
        self.queue["consecutive_failed"] = 0
        self.stop_task(task, "pr_open", f"opened {task['pr']}", remove_worktree=True)

    def pr_body(self, task: dict, review: dict) -> str:
        """What a person merging needs: who did it, what was checked, and every review finding."""
        run = task["run"]
        result = review.get("result") or {}

        def text(value) -> str:  # reviewer text: one line, no @mentions or issue links (closing keywords)
            return re.sub(r"([@#])", "\\1\u200b", " ".join(str(value if value is not None else "").split()))

        def code(value) -> str:
            value = " ".join(str(value).split())
            fence = "`" * (max((len(m) for m in re.findall(r"`+", value)), default=0) + 1)
            return f"{fence} {value} {fence}"

        attempts = task["attempts"]
        lines = [f"Task {task['id']} ({task['spec']}), by herdr-cocla loop. Not merged by the loop.", "",
                 f"Implemented by: {', '.join(t for t in run['targets_used'] if t != task['review'])}"
                 f" ({attempts} attempt{'s' if attempts != 1 else ''}).", "", "## Verify", ""]
        verified = run.get("verified") or []
        lines += [f"- {code(v['cmd'])}: exit {v['exit_code']} ({v.get('duration_s')} s)" for v in verified] or [
            f"- none (`verify` is {'not set' if not task.get('verify') else 'set but no result was kept'})"]
        findings = [f for f in result.get("findings") or [] if isinstance(f, dict)]
        lines += ["", f"## Review by {task['review']}", "", text(result.get("summary"))[:5000] or "(no summary)", ""]
        sent_back = sum(e.get("cause") == "review_findings" for e in task.get("history", []))
        if sent_back:
            lines += [f"Earlier reviews sent it back {sent_back} time(s) for P0/P1 findings, since fixed.", ""]
        if findings:
            lines += ["P0 and P1 findings send the task back before a pull request opens; these were passed on"
                      " for a person to judge.", "", "| Severity | File | Finding |", "|---|---|---|"]
            for f in sorted(findings, key=lambda f: str(f.get("severity", "P9")).upper()):
                where = text(f.get("file")) + (f":{text(f['line'])}" if f.get("line") else "")
                finding = text(f.get("message") or f.get("title") or f.get("summary") or f.get("body"))[:500]
                lines.append(f"| {text(f.get('severity')) or '?'} | {where.replace('|', chr(92) + '|')}"
                             f" | {finding.replace('|', chr(92) + '|')} |")
        else:
            lines.append("No findings.")
        body = "\n".join(lines) + "\n"
        return body if len(body) <= PR_BODY_CHARS else body[:PR_BODY_CHARS] + "\n\n(truncated)\n"

    def check_pr(self, task: dict) -> None:
        if not task.get("pr"):
            return
        state, _, base = _run(["gh", "pr", "view", task["pr"], "--json", "state,baseRefName", "-q",
                               '.state + " " + .baseRefName'], self.repo).stdout.strip().partition(" ")
        want = (task.get("run") or {}).get("base") or self.queue.get("base") or "main"
        if state == "MERGED" and base != want:  # e.g. retargeted onto a stacked branch: not in WANT yet
            self.stop_task(task, "blocked_owner", f"{task['pr']} was merged into {base}, not {want}; set the task"
                           f" to merged in .loop/state.json once its change is in {want}")
        elif state == "MERGED":
            task["state"] = "merged"
            self.note(task, "merged")
        elif state == "CLOSED":
            self.stop_task(task, "blocked_owner", f"{task['pr']} was closed without merging")

    def stop_task(self, task: dict, state: str, reason: str, remove_worktree: bool = False) -> None:
        run = task.get("run") or {}
        if run.get("request"):
            _cli("cancel", run["wait_repo"], run["wait_target"], run["request"])
            run["request"] = None
        used = run.get("targets_used", [])
        for index, target in enumerate(used):
            last = remove_worktree and index == len(used) - 1
            _cli("stop", run["worktree"], target, *(["--remove-worktree"] if last else []))
        task["state"] = state
        task["reason"] = reason
        self.note(task, f"{state}: {reason}")
        if state == "failed":
            self.queue["consecutive_failed"] = self.queue.get("consecutive_failed", 0) + 1
            if self.queue["consecutive_failed"] >= FAILED_IN_A_ROW and not self.queue.get("halted"):
                self.queue["halted"] = f"{FAILED_IN_A_ROW} tasks failed in a row; remove this key from .loop/state.json to resume"
                self.notify(f"herdr-cocla loop halted in {self.repo}: {self.queue['halted']}")
        if state in {"failed", "blocked_owner"}:
            self.inbox(task, state, reason)
        if state in {"failed", "blocked_owner", "pr_open"}:
            self.notify(f"herdr-cocla loop {self.repo.name} {task.get('id', '?')}: {state}: {reason.splitlines()[0]}")

    @staticmethod
    def idle_grace() -> int:
        try:
            from .config import Config

            return int(Config.load().implement_idle_grace_seconds)
        except (OSError, ValueError, TypeError, AttributeError):
            return LATE_IDLE_GRACE

    def put_off(self, task: dict, kind: str, why: str) -> None:
        """Leave the submission to the next pass, without using an attempt; tell the owner once after an hour."""
        run = task["run"]
        run.update(request=None, kind=kind)
        since = run.setdefault("put_off_since", int(time.time()))
        if time.time() - since >= PUT_OFF_NOTICE and not run.get("put_off_noticed"):
            run["put_off_noticed"] = True
            self.inbox(task, f"{kind} put off for an hour", why)
            self.notify(f"herdr-cocla loop {self.repo.name} {task.get('id', '?')}: {kind} put off for an hour: {why}")
        self.note(task, f"{kind} put off: {why}")

    def inbox(self, task: dict, title: str, body: str) -> None:
        with (self.repo / ".loop" / "owner-inbox.md").open("a", encoding="utf-8") as inbox:
            inbox.write(f"\n## {_now()} {task.get('id', '?')}: {title}\n\n{body}\n")

    def notify(self, message: str) -> None:
        command = os.environ.get("HERDR_LOOP_NOTIFY")
        if not command:
            return
        try:
            subprocess.run([*shlex.split(command), message], timeout=30, capture_output=True)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
