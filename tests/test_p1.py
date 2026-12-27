"""Failure causes, cancel, capacity, jobs, policy checks, continuing a job, timeouts (ADR-0012)."""
import io
import json
import os
import subprocess
import time
import unittest
from itertools import chain, repeat
from types import SimpleNamespace
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from herdr_cocla import gitguard
from herdr_cocla.broker import ReviewBroker
from herdr_cocla.config import Config
from herdr_cocla.errors import CoclaError
from herdr_cocla.failures import classify
from herdr_cocla.poststeps import apply, pattern_regex
from herdr_cocla.review import ReviewWorkflow
from herdr_cocla.service import CoclaService
from herdr_cocla.storage import atomic_json

from test_service import FakeHc, ServiceTests


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


class ClassifyTests(unittest.TestCase):
    def test_causes(self):
        self.assertEqual(classify("agent_status_unavailable"), {"cause": "trust_prompt", "retryable": True})
        self.assertEqual(classify("worktree_busy"), {"cause": "worktree", "retryable": False})
        self.assertEqual(classify(result={"status": "needs_input"}), {"cause": "needs_input", "retryable": False})
        self.assertEqual(classify(result={"status": "blocked"})["cause"], "sandbox")
        self.assertEqual(classify(result={"status": "failed", "error": {"code": "git_state_changed"}})["cause"],
                         "git_violation")
        self.assertEqual(classify("protocol_incomplete", stop_failure="rate_limit")["cause"], "rate_limit")
        self.assertEqual(classify(result={"status": "failed"})["cause"], "worker_failed")

    def test_broker_failure_replies_carry_the_cause(self):
        with TemporaryDirectory() as temp:
            broker = ReviewBroker(Path(temp) / "q", Path(temp), "x-codex")
            broker.results.mkdir(parents=True)
            broker._fail(broker.results / "review-0.json", "review-0", CoclaError("job_timeout", "slow"))
            reply = json.loads((broker.results / "review-0.json").read_text())
        self.assertEqual(reply["failure"], {"cause": "timeout", "retryable": True})


class CancelAndCapacityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.workflow = ReviewWorkflow(self.root, "codex", directory=self.root / "q")
        for path in (self.workflow.broker.inbox, self.workflow.broker.results, self.workflow.broker.inflight):
            path.mkdir(parents=True)
        self.service = Mock()

    def tearDown(self):
        self.temp.cleanup()

    def test_queued_request_is_withdrawn_with_a_cancelled_reply(self):
        atomic_json(self.workflow.broker.inbox / "review-0.json", {"id": "review-0", "task": "x"})
        self.assertTrue(self.workflow.cancel(self.service, "review-0")["withdrawn"])
        self.assertFalse((self.workflow.broker.inbox / "review-0.json").exists())
        reply = json.loads((self.workflow.broker.results / "review-0.json").read_text())
        self.assertEqual((reply["error"]["code"], reply["failure"]["cause"]), ("cancelled", "cancelled"))
        self.service.cancel_job.assert_not_called()

    def test_running_request_cancels_its_job(self):
        atomic_json(self.workflow.broker.inflight / "review-0.json", {"job_id": "j1"})
        self.service.cancel_job.return_value = {"ok": True, "cancel_requested": True}
        self.assertTrue(self.workflow.cancel(self.service, "review-0")["cancel_requested"])
        self.service.cancel_job.assert_called_once_with("j1")

    def test_unknown_and_finished_requests(self):
        with self.assertRaises(CoclaError):
            self.workflow.cancel(self.service, "review-0")
        atomic_json(self.workflow.broker.results / "review-0.json", {"ok": True})
        self.assertTrue(self.workflow.cancel(self.service, "review-0")["already_completed"])

    def test_a_new_worker_beyond_the_limit_is_refused(self):
        self.service.config.max_live_workers = 2
        self.service.live_sessions.return_value = ["a-codex", "b-codex"]
        with self.assertRaises(CoclaError) as raised:
            self.workflow._check_capacity(self.service)
        self.assertEqual(raised.exception.code, "capacity")
        self.service.live_sessions.return_value = ["a-codex", self.workflow.broker.session]
        self.workflow._check_capacity(self.service)  # its own worker does not count as new


class RegistryTests(unittest.TestCase):
    def test_jobs_list_and_finished_sessions_are_forgotten(self):
        with TemporaryDirectory() as temp:
            fake = FakeHc()
            service = CoclaService(Path(temp), Config(), fake)
            service.start_session("alive", Path(temp))
            service.start_session("done", Path(temp))
            fake.terminals[service.session("done")["terminal"]]["state"] = "finished"
            self.assertEqual(service.live_sessions(), ["alive"])
            self.assertEqual(service.cleanup()["sessions_forgotten"], ["done"])
            job = service.jobs / "0193f3f0-0000-7000-8000-000000000000"
            job.mkdir()
            atomic_json(job / "request.json", {"job_id": job.name, "state": "finished", "mode": "review"})
            self.assertEqual([item["job_id"] for item in service.list_jobs(state="finished")], [job.name])
            self.assertEqual(service.list_jobs(state="running"), [])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.repo = Path(self.temp.name)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "a.sh").write_text("x\n")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "lib.rs").write_text("#[test]\nfn a() {}\n#[tokio::test]\nasync fn b() {}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "i")

    def tearDown(self):
        self.temp.cleanup()

    def run_job(self, edit, **policy):
        git(self.repo, "checkout", "-q", "--", ".")
        git(self.repo, "clean", "-qfd")
        before = gitguard.snapshot(self.repo)
        edit()
        reply = {"ok": True, "result": {"status": "completed", "git_check": gitguard.verify(self.repo, before)}}
        return apply(reply, self.repo, verify=[], message=None, push=False, timeout=10, **policy)

    def test_existing_protected_files_cannot_change_but_new_ones_may_be_added(self):
        reply = self.run_job(lambda: (self.repo / "tests" / "new.sh").write_text("y\n"), protect=["tests/**"])
        self.assertTrue(reply["ok"], reply)
        reply = self.run_job(lambda: (self.repo / "tests" / "a.sh").unlink(), protect=["tests/**"])
        self.assertEqual(reply["policy_violations"], ["protected file changed: tests/a.sh"])
        self.assertEqual(reply["failure"]["cause"], "policy")

    def test_changes_must_stay_in_the_allowed_paths(self):
        reply = self.run_job(lambda: (self.repo / "README").write_text("r\n"), allowed=["src/**"])
        self.assertEqual(reply["policy_violations"], ["outside the allowed paths: README"])

    def test_removed_rust_tests_are_caught_inside_source_files(self):
        reply = self.run_job(lambda: (self.repo / "src" / "lib.rs").write_text("#[test]\nfn a() {}\n"), keep_tests=True)
        self.assertEqual(reply["policy_violations"], ["Rust tests removed from src/lib.rs"])

    def test_prose_is_not_a_pattern(self):
        with self.assertRaises(CoclaError):
            pattern_regex("existing files under tests/** (new files allowed)")
        self.assertTrue(pattern_regex("crates/*/tests/**").fullmatch("crates/a/tests/x/y.rs"))
        self.assertFalse(pattern_regex("crates/*/tests/**").fullmatch("crates/a/b/tests/y.rs"))
        self.assertTrue(pattern_regex("tools").fullmatch("tools/heavy.sh"))

    def test_commit_without_verify_warns(self):
        before = gitguard.snapshot(self.repo)
        (self.repo / "n.txt").write_text("n\n")
        reply = {"ok": True, "result": {"status": "completed", "git_check": gitguard.verify(self.repo, before)}}
        with patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}):
            reply = apply(reply, self.repo, verify=[], message="m", push=False, timeout=10)
        self.assertTrue(reply["ok"])
        self.assertIn("without --verify", reply["warnings"][0])


class ContinueAndTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "init")
        self.fake = FakeHc()
        self.service = CoclaService(self.root / "state", Config(send_timeout_seconds=10, implement_enabled=True,
                                                                implement_timeout_seconds=60), self.fake)
        self.service.start_session("impl", self.repo)

    def tearDown(self):
        self.temp.cleanup()

    def worker(self, action):
        def on_send(terminal, prompt, count):
            action()
            ServiceTests._write_result(self, prompt)
        self.fake.on_send = on_send

    def test_a_job_continues_on_exactly_the_previous_changes(self):
        self.worker(lambda: (self.repo / "a.txt").write_text("two\n"))
        first = self.service.delegate("impl", "implement", "step 1")["job_id"]
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("impl", "implement", "step 2")
        self.assertEqual(raised.exception.code, "worktree_dirty")
        self.worker(lambda: (self.repo / "b.txt").write_text("b\n"))
        second = self.service.delegate("impl", "implement", "step 2", continue_from=first)
        self.assertTrue(second["result"]["git_check"]["ok"])
        self.assertIn(f"continues job {first}", self.fake.sent[-1][1])
        (self.repo / "a.txt").write_text("someone else\n")
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("impl", "implement", "step 3", continue_from=second["job_id"])
        self.assertEqual(raised.exception.code, "continue_mismatch")

    def test_broker_accepts_continue_from_only_on_implement(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "review-0.json"
            job = "0193f3f0-0000-7000-8000-000000000000"
            atomic_json(path, {"id": "review-0", "task": "t", "mode": "implement", "continue_from": job})
            self.assertEqual(ReviewBroker._task(path), ("t", "implement", job))
            atomic_json(path, {"id": "review-0", "task": "t", "continue_from": job})
            with self.assertRaises(CoclaError):
                ReviewBroker._task(path)

    def test_a_worker_still_working_at_the_deadline_is_interrupted(self):
        self.fake.interrupt = Mock(return_value={"outcome": "stopped"})

        def keep_working(terminal, prompt, count):
            self.fake.terminals[terminal]["status"] = {"app": "claude-code", "state": "working"}
        self.fake.on_send = keep_working
        original = self.fake.send_wait

        def send_wait(terminal, prompt, timeout):
            result = original(terminal, prompt, timeout)
            self.fake.terminals[terminal]["status"] = {"app": "claude-code", "state": "working"}
            return result
        self.fake.send_wait = send_wait
        clock = SimpleNamespace(monotonic=chain([0], repeat(10_000)).__next__, sleep=time.sleep, time=time.time)
        with patch("herdr_cocla.service.time", clock), patch.object(self.service, "_await_late_result"), \
             self.assertRaises(CoclaError) as raised:
            self.service.delegate("impl", "implement", "long")
        self.assertEqual(raised.exception.code, "job_timeout")
        self.assertTrue(raised.exception.details["worker_left_working"])
        self.fake.interrupt.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class LeftoverProcessTests(unittest.TestCase):
    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc")
    def test_stop_ends_a_worker_child_that_outlives_the_terminal(self):
        from herdr_cocla.review import _end_leftovers, _worker_processes

        # A shell (the "terminal program") with a child that ignores the terminal going away.
        shell = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
        try:
            time.sleep(0.3)
            hc = Mock()
            hc.get.return_value = {"pid": shell.pid}
            processes = _worker_processes(hc, "t1")
            self.assertEqual(len(processes), 2)
            child = next(pid for pid in processes if pid != shell.pid)
            shell.kill()
            shell.wait()
            self.assertEqual(_end_leftovers(processes, grace=2), [child])
            from herdr_cocla.storage import process_instance
            self.assertIsNone(process_instance(child))
        finally:
            shell.kill()

    def test_a_reused_pid_is_left_alone(self):
        from herdr_cocla.review import _end_leftovers

        other = subprocess.Popen(["sleep", "30"])
        try:
            self.assertEqual(_end_leftovers({other.pid: "another-process"}, grace=0.2), [])
            self.assertIsNone(other.poll())
        finally:
            other.kill()
            other.wait()


class ReviewFixTests(unittest.TestCase):
    def test_trailing_slash_and_dot_slash_patterns(self):
        self.assertTrue(pattern_regex("ci/").fullmatch("ci/a.sh"))
        self.assertTrue(pattern_regex("./ci").fullmatch("ci/a.sh"))

    def test_a_request_withdrawn_while_claimed_is_not_run(self):
        with TemporaryDirectory() as temp:
            broker = ReviewBroker(Path(temp) / "q", Path(temp), "x-codex")
            for path in (broker.inbox, broker.results, broker.inflight, broker.attempts):
                path.mkdir(parents=True, exist_ok=True)
            request = broker.inbox / "review-0.json"
            atomic_json(request, {"id": "review-0", "task": "t"})

            def withdrawn(name):
                request.unlink()  # cancel removes it just as the broker claims it
                return "identity"
            with patch.object(broker, "_request_identity", withdrawn), patch.object(broker, "_cli") as cli:
                broker._review(request, broker.results / "review-0.json")
            cli.assert_not_called()
            reply = json.loads((broker.results / "review-0.json").read_text())
            self.assertEqual(reply["failure"]["cause"], "cancelled")

    def test_a_cancelled_job_is_reported_as_cancelled(self):
        with TemporaryDirectory() as temp:
            broker = ReviewBroker(Path(temp) / "q", Path(temp), "x-codex")
            for path in (broker.inbox, broker.results, broker.inflight, broker.attempts):
                path.mkdir(parents=True, exist_ok=True)
            request = broker.inbox / "review-0.json"
            atomic_json(request, {"id": "review-0", "task": "t"})

            def delegate(*args):
                job = args[args.index("--job-id") + 1]
                return {"ok": True, "job_id": job, "cancelled": True}
            with patch.object(broker, "_cli", delegate), patch.object(broker, "_stop_failure", return_value=None):
                broker._review(request, broker.results / "review-0.json")
            reply = json.loads((broker.results / "review-0.json").read_text())
            self.assertEqual(reply["failure"], {"cause": "cancelled", "retryable": False})

    def test_a_stop_failure_during_the_job_is_found(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            broker = ReviewBroker(root / "q", root, "x-claude")
            job = "0193f3f0-0000-7000-8000-000000000000"
            instance = "a" * 32
            (root / "jobs" / job).mkdir(parents=True)
            atomic_json(root / "jobs" / job / "request.json",
                        {"job_id": job, "claude_instance": instance, "created_at": "2026-01-01T00:00:00Z"})
            atomic_json(root / "claude-observations" / instance / "StopFailure.json", {"reason": "rate_limit"})
            atomic_json(root / "jobs" / job / "request.json",  # a later state write touches the directory
                        {"job_id": job, "claude_instance": instance, "created_at": "2026-01-01T00:00:00Z", "state": "finished"})
            with patch("herdr_cocla.broker.state_dir", return_value=root):
                self.assertEqual(broker._stop_failure(job), "rate_limit")
