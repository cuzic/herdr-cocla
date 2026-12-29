"""herdr-cocla loop: the queue driver (ADR-0013), against a real Git repo and a scripted herdr-cocla."""
import json
import time
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from herdr_cocla import gitguard, loop


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


class FakeCocla:
    """Answers submit/wait/cancel/stop like the CLI; each wait pops the next scripted reply."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.calls = []
        self.replies = []  # (exit code, reply, worktree edit) per wait
        self.count = 0
        self.submit_errors = []  # error codes for the next submits
        self.stop_fails = False
        self.jobs = {}  # job get replies by job id
        self.recovered = {"ok": True}  # the job recover reply

    def __call__(self, *args, env=None):
        self.calls.append(args)
        command = args[0]
        if command == "submit" and self.submit_errors:
            return 1, {"ok": False, "error": {"code": self.submit_errors.pop(0), "message": "x"}}
        if command == "job":
            return 0, self.jobs[args[2]] if args[1] == "get" else self.recovered
        if command == "stop" and self.stop_fails:
            return 1, {"ok": False, "state": "stop_pending"}
        if command == "submit":
            self.count += 1
            repo = Path(args[1])
            if "--worktree" in args:
                base = args[args.index("--base") + 1] if "--base" in args else None
                repo = gitguard.ensure_worktree(self.repo, args[args.index("--worktree") + 1], base)
            return 0, {"ok": True, "id": f"review-{self.count}", "repo": str(repo), "target": args[2]}
        if command == "wait":
            code, reply, edit = self.replies.pop(0)
            if edit:
                edit(Path(args[1]))
            if reply.get("ok") and reply.get("commit") == "do":
                git(args[1], "add", "-A")
                git(args[1], "commit", "-q", "-m", "work")
                reply = {**reply, "commit": {"sha": git(args[1], "rev-parse", "HEAD")}}
            return code, {"id": args[3], **reply}
        return 0, {"ok": True}

    def commands(self, name):
        return [call for call in self.calls if call[0] == name]


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "t1.md").write_text("# Add the thing\n\nDo it.\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "-u", "origin", "main")
        git(self.repo, "remote", "set-head", "origin", "main")
        (self.repo / ".loop").mkdir()
        self.write_queue([self.task("t1")])
        self.cocla = FakeCocla(self.repo)
        self.gh = []
        self.home = root / "home"
        (self.home / "handoffs").mkdir(parents=True)
        for target, value in (("herdr_cocla.loop._cli", self.cocla), ("herdr_cocla.loop._run", self.run_cmd),
                              ("herdr_cocla.loop._spawn_wait", self.spawn_wait),
                              ("pathlib.Path.home", lambda: self.home)):
            self.enterContext(patch(target, value))

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def task(name, **extra):
        return {"id": name, "spec": "docs/t1.md", "depends_on": [], "targets": ["muse", "codex", "sonnet"],
                "verify": "true", "protect": ["tests/**"], "allowed_paths": [], "review": "codex",
                "state": "todo", **extra}

    def write_queue(self, tasks, **extra):
        (self.repo / ".loop" / "state.json").unlink(missing_ok=True)
        (self.repo / ".loop" / "queue.json").write_text(json.dumps({"max_parallel": 2, "tasks": tasks, **extra}))

    def queue(self):
        """The queue as the driver sees it: queue.json with state.json over it."""
        return loop.Driver(self.repo.resolve(), self.repo.resolve() / ".loop" / "queue.json").queue

    def spawn_wait(self, out, args, env):
        """Stands in for the background wait: it answers at once, unless the test holds it."""
        if not getattr(self, "hold_wait", False):
            code, reply = self.cocla(*args, env=env)
            out.write_text(json.dumps({"request": args[3], "code": code, "reply": reply}))
        return os.getpid()

    def run_cmd(self, argv, cwd):
        if argv[0] == "gh":
            if "--body-file" in argv:
                argv = [*argv, Path(argv[argv.index("--body-file") + 1]).read_text()]
            self.gh.append(argv)
            out = "https://example.invalid/pr/1\n" if argv[2] == "create" else getattr(self, "pr_view", "OPEN main\n")
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True)

    def test_a_task_goes_from_todo_to_an_open_pr_and_is_cleaned_up(self):
        loop.run_once(self.repo)
        submit = self.cocla.commands("submit")[0]
        self.assertEqual(submit[1:3], (str(self.repo.resolve()), "muse"))
        self.assertIn("--base", submit)
        self.assertIn("Add the thing", submit[-1])
        self.assertEqual(self.queue()["tasks"][0]["state"], "running")

        self.cocla.replies.append((3, {"ok": False, "state": "running"}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "running")
        wait = self.cocla.commands("wait")[0]
        for flag in ("--protect", "--verify", "--keep-tests", "--commit-message"):
            self.assertIn(flag, wait)

        self.cocla.replies.append((0, {"ok": True, "job_id": "j1", "commit": "do",
                                       "verify": [{"cmd": "true", "exit_code": 0, "duration_s": 0.1}]},
                                   lambda wt: (wt / "thing.txt").write_text("x\n")))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "reviewing")
        self.assertEqual(self.cocla.commands("submit")[-1][2], "codex")

        self.cocla.replies.append((0, {"ok": True, "result": {"status": "completed", "summary": "fine", "findings": [
            {"severity": "P2", "file": "src/config.rs", "line": 1518, "message": "漢字 alias | missing\r@x Fixes #1"},
            {"severity": "P3", "title": "nit"}]}}, None))
        loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        body = next(c for c in self.gh if c[2] == "create")[-1]
        self.assertIn("- ` true `: exit 0 (0.1 s)", body)
        self.assertIn("| P2 | src/config.rs:1518 | 漢字 alias \\| missing @\u200bx Fixes #\u200b1 |", body)
        self.assertIn("| P3 |  | nit |", body)
        self.assertFalse(list((self.repo / ".loop").glob(".pr-body-*")))
        self.assertEqual((task["state"], task["pr"]), ("pr_open", "https://example.invalid/pr/1"))
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "loop-t1"), "work")
        self.assertIn("--remove-worktree", self.cocla.commands("stop")[-1])
        self.assertFalse(any("merge" in call for call in self.gh))

    def test_a_late_result_after_unknown_delivery_is_continued_not_thrown_away(self):
        loop.run_once(self.repo)
        lost = (1, {"ok": False, "job_id": "j1", "error": {"code": "interrupted_unknown"},
                    "failure": {"cause": "timeout", "retryable": True}}, None)
        self.cocla.replies.append(lost)
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["run"]["late_job"], "j1")
        self.cocla.jobs["j1"] = {"ok": True, "request": {"state": "interrupted_unknown"}, "result": None}
        loop.run_once(self.repo)  # still waiting: nothing submitted, nothing stopped
        self.assertEqual(len(self.cocla.commands("submit")), 1)
        self.assertEqual(self.cocla.commands("stop"), [])
        self.cocla.jobs["j1"] = {"ok": True, "request": {"state": "finished"}, "result": {
            "status": "completed", "summary": "made it linear", "git_check": {"ok": True}}}
        loop.run_once(self.repo)
        again = self.cocla.commands("submit")[-1]
        self.assertEqual(again[again.index("--continue-from") + 1], "j1")
        self.assertIn("made it linear", again[-1])
        self.assertNotIn("late_job", self.queue()["tasks"][0]["run"])

    def test_a_late_result_that_never_comes_is_retried_after_the_wait(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "job_id": "j1", "error": {"code": "interrupted_unknown"}}, None))
        loop.run_once(self.repo)
        self.cocla.jobs["j1"] = {"ok": True, "request": {"state": "interrupted_unknown"}, "result": None}
        with patch("herdr_cocla.loop.time.time", return_value=__import__("time").time() + loop.LATE_RESULT_WAIT + 1):
            loop.run_once(self.repo)
        again = self.cocla.commands("submit")[-1]
        self.assertNotIn("--continue-from", again)
        self.assertTrue(self.cocla.commands("stop"))  # stopped before the reset

    def test_an_idle_worker_without_a_result_ends_the_wait_early_and_needs_input_reaches_the_owner(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "job_id": "j1", "error": {"code": "interrupted_unknown"}}, None))
        loop.run_once(self.repo)
        self.cocla.jobs["j1"] = {"ok": True, "request": {"state": "interrupted_unknown"}, "result": None}
        self.cocla.recovered = {"ok": True, "jobs": [{"job_id": "j1", "worker": "idle"}]}
        loop.run_once(self.repo)
        self.assertEqual(len(self.cocla.commands("submit")), 1)  # idle, but not yet for long
        now = __import__("time").time() + loop.LATE_IDLE_GRACE + 1
        with patch("herdr_cocla.loop.time.time", return_value=now), \
                patch.object(loop.Driver, "idle_grace", return_value=0):
            loop.run_once(self.repo)
        self.assertNotIn("--continue-from", self.cocla.commands("submit")[-1])  # gave up well before 2 h
        self.cocla.replies.append((1, {"ok": False, "job_id": "j2", "error": {"code": "interrupted_unknown"}}, None))
        loop.run_once(self.repo)
        self.cocla.jobs["j2"] = {"ok": True, "request": {"state": "finished"},
                                 "result": {"status": "needs_input", "questions": ["Which API?"]}}
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.assertIn("Which API?", (self.repo / ".loop" / "owner-inbox.md").read_text())

    def test_a_wait_without_an_answer_goes_to_the_owner_not_to_a_reset(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((124, {"ok": False, "error": {"code": "cli_result_unknown", "message": "hung"}}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.assertEqual(len(self.cocla.commands("submit")), 1)

    def test_a_worker_is_stopped_before_its_worktree_is_reset(self):
        # f696: delivery unknown, the worker kept writing; the retry must not reset under it.
        loop.run_once(self.repo)
        worktree = Path(self.queue()["tasks"][0]["run"]["worktree"])
        self.cocla.stop_fails = True
        self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "timeout", "retryable": True},
                                       "error": {"code": "interrupted_unknown"}},
                                   lambda wt: (wt / "docs" / "t1.md").write_text("worker still writing\n")))
        loop.run_once(self.repo)
        self.assertEqual((worktree / "docs" / "t1.md").read_text(), "worker still writing\n")  # not reset
        self.assertEqual(len(self.cocla.commands("submit")), 1)
        self.assertEqual(self.queue()["tasks"][0]["attempts"], 1)
        self.cocla.stop_fails = False
        loop.run_once(self.repo)
        calls = [c[:3] for c in self.cocla.calls if c[0] in {"stop", "submit"}]
        self.assertEqual(calls[-4:], [("stop", str(worktree), t) for t in ("muse", "codex", "sonnet")]
                         + [("submit", str(self.repo.resolve()), "muse")])
        self.assertEqual((worktree / "docs" / "t1.md").read_text(), "# Add the thing\n\nDo it.\n")

    def test_failed_verify_goes_back_to_the_same_worker_on_its_changes(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "job_id": "j1", "result": {"git_check": {"ok": True}},
                                       "verify": [{"cmd": "make check", "exit_code": 1, "output_tail": "boom"}],
                                       "failure": {"cause": "verify", "retryable": True}}, None))
        loop.run_once(self.repo)
        again = self.cocla.commands("submit")[-1]
        self.assertEqual(again[2], "muse")
        self.assertEqual(again[again.index("--continue-from") + 1], "j1")
        self.assertIn("`make check` exited 1; the end of its output:\nboom", again[-1])

    def test_a_refused_continuation_starts_over_with_the_feedback_and_no_extra_attempt(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "job_id": "j1", "result": {"git_check": {"ok": True}},
                                       "verify": [{"cmd": "make check", "exit_code": 1, "output_tail": "boom"}],
                                       "failure": {"cause": "verify", "retryable": True}}, None))
        self.cocla.submit_errors = ["continue_mismatch"]
        loop.run_once(self.repo)
        refused, again = self.cocla.commands("submit")[-2:]
        self.assertIn("--continue-from", refused)
        self.assertNotIn("--continue-from", again)
        self.assertIn("boom", again[-1])
        self.assertIn("changes of job j1 are gone", again[-1])
        self.assertIn("stop", [call[0] for call in self.cocla.calls[-6:]])  # workers stopped before the reset
        task = self.queue()["tasks"][0]
        self.assertEqual((task["state"], task["attempts"]), ("running", 2))

    def test_rate_limit_falls_back_and_repeated_failures_move_on(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "rate_limit", "retryable": True}}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.cocla.commands("submit")[-1][2], "codex")
        for _ in range(3):
            self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "timeout", "retryable": True}}, None))
            loop.run_once(self.repo)
        self.assertEqual([c[2] for c in self.cocla.commands("submit")], ["muse", "codex", "codex", "codex", "sonnet"])

    def test_trust_prompt_moves_on_and_puts_the_screen_in_the_owner_inbox(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "trust_prompt", "retryable": True},
                                       "error": {"code": "agent_status_unavailable", "message": "no status",
                                                 "details": {"screen_untrusted": "Hooks need review"}}}, None))
        loop.run_once(self.repo)
        self.assertEqual([c[2] for c in self.cocla.commands("submit")], ["muse", "codex"])
        self.assertIn("Hooks need review", (self.repo / ".loop" / "owner-inbox.md").read_text())

    def test_undelivered_jobs_use_no_attempt_and_reach_the_owner_after_a_limit(self):
        loop.run_once(self.repo)
        for _ in range(loop.NOT_DELIVERED_LIMIT):
            self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "busy", "retryable": True},
                                           "error": {"code": "not_ready", "message": "took no input"}}, None))
            loop.run_once(self.repo)
            self.assertLessEqual(self.queue()["tasks"][0]["attempts"], 1)  # only the one just submitted
        task = self.queue()["tasks"][0]
        self.assertEqual(task["attempts"], 0)
        self.assertEqual(task["state"], "blocked_owner")
        self.assertIn("took no task", task["reason"])

    def test_no_target_taking_the_task_goes_to_the_owner_not_failed(self):
        self.write_queue([self.task("t1", targets=["muse", "codex"])])
        loop.run_once(self.repo)
        for _ in range(6):
            self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "busy", "retryable": True},
                                           "error": {"code": "not_ready", "message": "took no input"}}, None))
            loop.run_once(self.repo)
            if self.queue()["tasks"][0]["state"] != "running":
                break
        task = self.queue()["tasks"][0]
        self.assertEqual((task["state"], task["attempts"]), ("blocked_owner", 0))

    def test_a_late_worker_result_is_an_attempt_even_if_it_reads_busy(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "result": {"status": "failed", "error": {"code": "session_busy"}},
                                       "failure": {"cause": "busy", "retryable": True}}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["attempts"], 2)

    def test_a_pr_merged_into_another_base_is_not_merged(self):
        self.write_queue([self.task("t1", state="pr_open", pr="https://example.invalid/pr/1",
                                    run={"base": "main"})])
        self.pr_view = "MERGED impl/stack\n"
        loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        self.assertEqual(task["state"], "blocked_owner")
        self.assertIn("merged into impl/stack, not main", task["reason"])
        self.pr_view = "MERGED main\n"
        self.write_queue([self.task("t1", state="pr_open", pr="https://example.invalid/pr/1", run={"base": "main"})])
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "merged")

    def test_the_implement_wait_runs_outside_the_pass(self):
        loop.run_once(self.repo)
        self.hold_wait = True  # verify still queued: the pass does not wait for it
        loop.run_once(self.repo)
        loop.run_once(self.repo)  # still running: no second wait is started
        task = self.queue()["tasks"][0]
        self.assertEqual((task["state"], task["run"]["post"]["pid"]), ("running", os.getpid()))
        self.assertEqual(self.cocla.commands("wait"), [])
        answer = self.repo / ".loop" / f".wait-t1-{task['run']['request']}.json"
        answer.write_text(json.dumps({"request": "an-earlier-one", "code": 0, "reply": {"ok": True}}))
        with patch("herdr_cocla.loop.process_instance", return_value=task["run"]["post"]["instance"]):
            loop.run_once(self.repo)  # an earlier request's answer is not this one's
        self.assertIn("post", self.queue()["tasks"][0]["run"])
        answer.write_text(json.dumps({"request": task["run"]["request"], "code": 1,
                                      "reply": {"ok": False, "failure": {"cause": "timeout", "retryable": True}}}))
        loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        self.assertNotIn("post", task["run"])
        self.assertEqual(task["history"][0]["cause"], "timeout")

    def test_a_task_set_back_to_todo_starts_only_after_its_earlier_wait_ended(self):
        loop.run_once(self.repo)
        self.hold_wait = True
        loop.run_once(self.repo)  # the background wait is running
        state_file = self.repo / ".loop" / "state.json"
        state = json.loads(state_file.read_text())
        state["tasks"]["t1"]["state"] = "todo"  # the owner sets it back meanwhile
        state_file.write_text(json.dumps(state))
        submits = len(self.cocla.commands("submit"))
        loop.run_once(self.repo)
        self.assertEqual((self.queue()["tasks"][0]["state"], len(self.cocla.commands("submit"))), ("todo", submits))
        with patch("herdr_cocla.loop.process_instance", return_value=None), patch("os.kill", side_effect=ProcessLookupError):
            loop.run_once(self.repo)  # the wait has ended
        self.assertEqual(len(self.cocla.commands("submit")), submits + 1)

    def test_a_still_running_answer_starts_the_next_wait(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((3, {"ok": False, "state": "running"}, None))
        loop.run_once(self.repo)  # answered "running"
        self.assertNotIn("post", self.queue()["tasks"][0]["run"])
        self.hold_wait = True
        loop.run_once(self.repo)  # so the next pass asks again
        task = self.queue()["tasks"][0]
        self.assertEqual((task["state"], len(self.cocla.commands("wait"))), ("running", 1))
        self.assertIn("post", task["run"])

    def test_without_proc_a_live_pid_counts_as_running(self):
        self.assertTrue(loop._alive({"pid": os.getpid(), "instance": None, "since": int(__import__("time").time())}))
        self.assertFalse(loop._alive({"pid": os.getpid(), "instance": None, "since": 0}))

    def test_a_background_wait_that_died_without_a_result_goes_to_the_owner(self):
        loop.run_once(self.repo)
        self.hold_wait = True
        with patch("herdr_cocla.loop.process_instance", side_effect=["started", None]):
            loop.run_once(self.repo)
            loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        self.assertEqual(task["state"], "blocked_owner")
        self.assertIn("ended without a result", task["reason"])

    def test_needs_input_blocks_on_the_owner(self):
        loop.run_once(self.repo)
        self.cocla.replies.append((1, {"ok": False, "result": {"questions": ["Which API?"]},
                                       "failure": {"cause": "needs_input", "retryable": False}}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.assertIn("Which API?", (self.repo / ".loop" / "owner-inbox.md").read_text())
        self.assertEqual(len(self.cocla.commands("submit")), 1)

    def test_eight_attempts_then_failed(self):
        loop.run_once(self.repo)
        for _ in range(12):
            self.cocla.replies.append((1, {"ok": False, "job_id": "j", "result": {"git_check": {"ok": True}},
                                           "policy_violations": ["protected file changed: tests/a"],
                                           "failure": {"cause": "policy", "retryable": True}}, None))
            loop.run_once(self.repo)
            if self.queue()["tasks"][0]["state"] == "failed":
                break
        self.assertEqual(self.queue()["tasks"][0]["state"], "failed")
        self.assertEqual(len(self.cocla.commands("submit")), loop.MAX_ATTEMPTS)

    def test_stop_files_invalid_patterns_dependencies_and_hourly_limit(self):
        (self.home / "handoffs" / "STOP").touch()
        self.assertEqual(loop.run_once(self.repo)["stopped"], f"{self.home / 'handoffs' / 'STOP'} exists")
        (self.home / "handoffs" / "STOP").unlink()
        self.write_queue([self.task("t1", protect=["existing files under tests/** (new files allowed)"]),
                          self.task("t2", depends_on=["t1"])])
        loop.run_once(self.repo)
        self.assertEqual([t["state"] for t in self.queue()["tasks"]], ["blocked_owner", "todo"])
        self.assertEqual(self.cocla.calls, [])
        self.write_queue([self.task("t1"), self.task("t2")], max_per_hour=1)
        self.assertEqual(loop.run_once(self.repo)["stopped"], "hourly submission limit")
        self.assertEqual([t["state"] for t in self.queue()["tasks"]], ["running", "todo"])

    def test_five_failed_tasks_in_a_row_halt_the_loop(self):
        self.write_queue([self.task(f"t{i}", spec="missing.md") for i in range(6)], max_parallel=9)
        with patch.object(loop.Driver, "notify") as notify:
            loop.run_once(self.repo)  # a missing spec blocks rather than fails
        self.assertEqual({t["state"] for t in self.queue()["tasks"]}, {"blocked_owner"})
        waiting = {"target": 0, "request": "review-x", "kind": "implement", "wait_repo": str(self.repo),
                   "wait_target": "muse", "targets_used": [], "worktree": str(self.repo), "continue_job": None}
        self.write_queue([self.task(f"t{i}", state="running", attempts=1, history=[{"target": "muse"}], run=waiting)
                          for i in range(5)] + [self.task("t5")], max_parallel=9)
        self.cocla.replies += [(1, {"ok": False, "failure": {"cause": "worktree", "retryable": False}}, None)] * 5
        with patch.object(loop.Driver, "notify") as notify:
            result = loop.run_once(self.repo)
        states = [t["state"] for t in self.queue()["tasks"]]
        self.assertEqual(states, ["failed"] * 5 + ["todo"])
        self.assertIn("halted", self.queue())
        self.assertTrue(any("halted" in call.args[0] for call in notify.call_args_list))
        self.assertTrue(result["stopped"])

    def test_env_expands_for_verify(self):
        driver = loop.Driver(self.repo, self.repo / ".loop" / "queue.json")
        driver.queue["env"] = {"PATH": "$HOME/.cargo/bin:${PATH}"}
        with patch.dict("os.environ", {"HOME": "/h", "PATH": "/usr/bin"}):
            self.assertEqual(driver.env({})["PATH"], "/h/.cargo/bin:/usr/bin")


    def test_a_retry_put_off_by_stop_is_submitted_later_to_the_same_target(self):
        loop.run_once(self.repo)
        (self.repo / ".loop" / "STOP").touch()
        self.cocla.replies.append((1, {"ok": False, "failure": {"cause": "rate_limit", "retryable": True}}, None))
        loop.run_once(self.repo)
        loop.run_once(self.repo)
        self.assertEqual(len(self.cocla.commands("submit")), 1)
        (self.repo / ".loop" / "STOP").unlink()
        loop.run_once(self.repo)
        self.assertEqual([c[2] for c in self.cocla.commands("submit")], ["muse", "codex"])


    def test_review_fixes(self):
        # A non-worktree folder at the worktree path is never reset (it would reset the checkout).
        loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        self.assertEqual(task["run"]["branch"], "loop-t1")
        # broker died and the request could not be withdrawn: the owner decides.
        self.cocla.replies.append((4, {"ok": False, "state": "broker_dead", "job_id": "j1"}, None))
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.assertEqual(len(self.cocla.commands("submit")), 1)

    def test_state_lives_in_an_untracked_state_file_and_old_queues_migrate(self):
        self.write_queue([self.task("t1", state="running", attempts=2, history=[], halted="stop",
                                    run={"target": 1, "request": "review-old", "kind": "implement"})])
        git(self.repo, "add", ".loop/queue.json")
        git(self.repo, "commit", "-q", "-m", "queue")
        queue_text = (self.repo / ".loop" / "queue.json").read_text()
        driver = loop.Driver(self.repo, self.repo / ".loop" / "queue.json")
        driver.save()  # what a pass does first
        self.assertEqual(json.loads((self.repo / ".loop" / "state.json").read_text())["tasks"]["t1"]["run"]["request"],
                         "review-old")
        driver.queue["tasks"][0]["state"] = "failed"
        driver.save()
        self.assertEqual((self.repo / ".loop" / "queue.json").read_text(), queue_text)  # never written
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")  # state.json is excluded: pull stays clean
        self.assertEqual(self.queue()["tasks"][0]["state"], "failed")  # state.json wins over queue.json

    def test_owner_edits_during_a_pass_survive(self):
        driver = loop.Driver(self.repo, self.repo / ".loop" / "queue.json")
        on_disk = self.queue()
        on_disk["tasks"].append(self.task("t9"))
        (self.repo / ".loop" / "queue.json").write_text(json.dumps(on_disk))
        (self.repo / ".loop" / "state.json").write_text(json.dumps({"tasks": {"t8": {"state": "todo"}}}))
        driver.queue["tasks"][0]["state"] = "blocked_owner"
        driver.save()
        self.assertEqual([t["state"] for t in self.queue()["tasks"]], ["blocked_owner", "todo"])
        self.assertIn("t8", json.loads((self.repo / ".loop" / "state.json").read_text())["tasks"])

    def test_a_reserved_or_existing_branch_is_refused(self):
        git(self.repo, "branch", "loop-t1")
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.assertEqual(self.cocla.calls, [])


    def test_capacity_puts_the_submit_off_without_using_an_attempt(self):
        self.write_queue([self.task("t1"), self.task("t2")])
        self.cocla.submit_errors = ["capacity"]
        result = loop.run_once(self.repo)
        self.assertEqual(result["stopped"], "max_live_workers reached")
        self.assertEqual(len(self.cocla.commands("submit")), 1)  # t2 is not tried this pass
        task, other = self.queue()["tasks"]
        self.assertEqual((task["state"], task["attempts"], task["history"], other["state"]), ("running", 0, [], "todo"))
        self.cocla.submit_errors = ["session_busy"]
        loop.run_once(self.repo)
        loop.run_once(self.repo)
        task = self.queue()["tasks"][0]
        self.assertEqual((task["attempts"], task["run"]["request"]), (1, "review-2"))  # t2 started meanwhile and got review-1
        self.assertEqual([c[2] for c in self.cocla.commands("submit")], ["muse", "muse", "muse", "muse"])

    def test_session_names_over_32_characters_are_refused_and_check_reports_them(self):
        name = "k986-kanji-warnx"  # repo-loop-<id>-sonnet is 33 characters; codex fits
        self.write_queue([self.task(name), self.task("t1", depends_on=["nope"]), self.task("t1")])
        report = loop.check(self.repo)
        self.assertFalse(report["ok"])
        self.assertIn("repo-loop-k986-kanji-warnx-sonnet would be over 32", report["problems"][name][0])
        self.assertIn("at most 15 characters", report["problems"][name][0])
        self.assertIn("depends_on 'nope' is not a task id", report["problems"]["t1"])
        self.assertEqual(self.cocla.calls, [])
        loop.run_once(self.repo)
        self.assertEqual(self.queue()["tasks"][0]["state"], "blocked_owner")
        self.write_queue([self.task(5)])
        self.assertIn("the id must be a string", loop.check(self.repo)["problems"]["5"][0])
        self.write_queue([1, self.task("t1", depends_on="t0"), self.task("t2", state="merged", spec="gone.md")])
        report = loop.check(self.repo)
        self.assertIn("0", report["problems"])
        self.assertIn("depends_on must be a list", report["problems"]["t1"][0])
        self.assertNotIn("t2", report["problems"])
        self.write_queue([self.task("t1")])
        self.assertEqual(loop.check(self.repo), {"ok": True, "tasks": 1, "problems": {}})

    def test_a_long_put_off_is_told_to_the_owner_once(self):
        loop.run_once(self.repo)  # t1 submitted
        driver = loop.Driver(self.repo, self.repo / ".loop" / "queue.json")
        task = driver.queue["tasks"][0]
        task["run"]["put_off_since"] = 0
        with patch.object(loop.Driver, "notify") as notify:
            driver.submitted(task, "muse", "implement", 1, {"ok": False, "error": {"code": "capacity"}})
            driver.submitted(task, "muse", "implement", 1, {"ok": False, "error": {"code": "capacity"}})
        self.assertEqual(notify.call_count, 1)
        driver.submitted(task, "muse", "implement", 0, {"ok": True, "id": "r", "repo": str(self.repo)})
        self.assertNotIn("put_off_since", task["run"])

    def test_a_task_without_an_id_or_a_half_written_queue_does_not_abort(self):
        self.write_queue([{"state": "todo", "spec": "docs/t1.md"}, self.task("t2")])
        result = loop.run_once(self.repo)
        self.assertEqual([t["state"] for t in self.queue()["tasks"]], ["todo", "running"])
        self.assertIn("1 task(s) without an id skipped", result["actions"])
        driver = loop.Driver(self.repo, self.repo / ".loop" / "queue.json")
        (self.repo / ".loop" / "state.json").write_text('{"tasks": {')
        driver.queue["tasks"][1]["run"]["request"] = "review-kept"
        driver.save()
        self.assertEqual(self.queue()["tasks"][1]["run"]["request"], "review-kept")
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()


class DetachedWaitTests(unittest.TestCase):
    def test_the_detached_wait_writes_its_answer_after_this_process_moves_on(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"INVOCATION_ID": ""}):
            out = Path(temp) / "answer.json"
            pid = loop._spawn_wait(out, ["--version"], None)
            for _ in range(100):
                if out.exists():
                    break
                time.sleep(0.1)
            answer = json.loads(out.read_text())
            self.assertNotEqual(pid, os.getpid())
            self.assertIn("code", answer)
            self.assertIsInstance(answer["reply"], dict)
