"""Stopping queues, dead brokers, one writer per worktree, upstream warnings."""
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from herdr_cocla import gitguard
from herdr_cocla.config import Config
from herdr_cocla.errors import CoclaError
from herdr_cocla.review import ReviewWorkflow
from herdr_cocla.service import CoclaService
from herdr_cocla.storage import atomic_json

from test_service import FakeHc


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


class StopTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "proj"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "init")
        self.service = CoclaService(self.root / "state", Config(), FakeHc())
        self.service.hc.kill = Mock()

    def tearDown(self):
        self.temp.cleanup()

    def workflow(self, repo):
        return ReviewWorkflow(repo, "codex", directory=self.root / "queue", require_repo=False)

    def test_stop_kills_the_worker_and_forgets_it_even_after_the_worktree_is_gone(self):
        path = gitguard.ensure_worktree(self.repo, "part")
        self.service.start_session("proj-part-codex", path)
        terminal = self.service.session("proj-part-codex")["terminal"]
        git(self.repo, "worktree", "remove", str(path))
        reply = self.workflow(path).stop(self.service, timeout=1)
        self.assertEqual(reply["broker"], "not_running")
        self.service.hc.kill.assert_called_once_with(terminal)
        with self.assertRaises(CoclaError):
            self.service.session("proj-part-codex")

    def test_stop_removes_a_clean_worktree_but_never_the_main_checkout_or_changes(self):
        path = gitguard.ensure_worktree(self.repo, "part")
        (path / "wip.txt").write_text("x")
        with self.assertRaises(CoclaError) as raised:
            self.workflow(path).stop(self.service, timeout=1, remove_worktree=True)
        self.assertEqual(raised.exception.code, "worktree_not_removed")
        (path / "wip.txt").unlink()
        self.assertEqual(self.workflow(path).stop(self.service, timeout=1, remove_worktree=True)["worktree"], "removed")
        self.assertFalse(path.exists())
        with self.assertRaises(CoclaError) as raised:
            self.workflow(self.repo).stop(self.service, timeout=1, remove_worktree=True)
        self.assertEqual(raised.exception.code, "not_a_linked_worktree")

    def test_stop_refuses_a_session_registered_for_another_directory(self):
        other = self.root / "other"
        other.mkdir()
        self.service.start_session("proj-codex", other)
        with self.assertRaises(CoclaError) as raised:
            self.workflow(self.repo).stop(self.service, timeout=1)
        self.assertEqual(raised.exception.code, "session_cwd_mismatch")
        self.service.hc.kill.assert_not_called()


class DeadBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.repo = Path(self.temp.name).resolve()
        self.workflow = ReviewWorkflow(self.repo, "codex", directory=self.repo / "queue")
        for path in (self.workflow.broker.inbox, self.workflow.broker.results, self.workflow.broker.inflight):
            path.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def wait(self, timeout):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = self.workflow.wait("review-0", timeout=timeout)
        return code, json.loads(output.getvalue())

    def test_inflight_request_without_a_broker_is_broker_dead(self):
        atomic_json(self.workflow.broker.inflight / "review-0.json", {"job_id": "j1"})
        self.assertEqual(self.wait(60), (4, {"ok": False, "id": "review-0", "state": "broker_dead", "job_id": "j1", "queued": False,
                                         "failure": {"cause": "broker_dead", "retryable": True}}))

    def test_queued_request_without_a_broker_is_broker_dead(self):
        atomic_json(self.workflow.broker.inbox / "review-0.json", {"id": "review-0", "task": "x"})
        self.assertEqual(self.wait(60)[0], 4)

    def test_a_restart_in_progress_is_not_a_dead_broker(self):
        atomic_json(self.workflow.broker.inbox / "review-0.json", {"id": "review-0", "task": "x"})
        with self.workflow._queue_control():
            self.assertEqual(self.workflow.request_state("review-0")["state"], "queued")

    def test_running_request_times_out_with_its_state(self):
        atomic_json(self.workflow.broker.inflight / "review-0.json", {"job_id": "j1"})
        with patch.object(self.workflow.broker, "is_running", return_value=True):
            self.assertEqual(self.wait(0), (3, {"ok": False, "id": "review-0", "state": "running", "job_id": "j1"}))

    def test_broker_leaves_when_its_repository_is_gone(self):
        broker = self.workflow.broker
        broker.repo = self.repo / "deleted"
        self.assertEqual(broker._gone(), "repo_missing")
        broker.repo = self.repo
        with patch.object(broker, "_verify_session", side_effect=CoclaError("session_unavailable", "finished")):
            self.assertEqual(broker._gone(), "session_unavailable")
        with patch.object(broker, "_verify_session", side_effect=CoclaError("hc_timeout", "slow")):
            self.assertIsNone(broker._gone())  # transient: keep serving


class WorktreeLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = CoclaService(self.root / "state", Config(), FakeHc())
        self.job = self.root / "job"
        self.job.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def request(self, terminal, mode="implement"):
        return {"terminal": terminal, "mode": mode, "working_directory": str(self.root), "state": "created"}

    def test_second_writer_in_the_same_worktree_is_refused_whatever_the_worker(self):
        with self.service._lock_for_submission(self.job, self.request("t1"), 0):
            with self.assertRaises(CoclaError) as raised:
                with self.service._lock_for_submission(self.job, self.request("t2"), 0):
                    pass
            self.assertEqual(raised.exception.code, "worktree_busy")
            with self.service._lock_for_submission(self.job, self.request("t3", mode="review"), 0):
                pass  # readers are not writers
        with self.service._lock_for_submission(self.job, self.request("t2"), 0):
            pass


class UpstreamTests(unittest.TestCase):
    def test_a_fetch_that_moves_the_upstream_is_a_warning(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            git(root, "init", "-q", "--bare", "-b", "main", str(root / "r.git"))
            git(root, "clone", "-q", str(root / "r.git"), str(root / "a"))
            git(root / "a", "commit", "-q", "--allow-empty", "-m", "1")
            git(root / "a", "push", "-q", "origin", "main")
            git(root, "clone", "-q", str(root / "r.git"), str(root / "b"))
            before = gitguard.snapshot(root / "a")
            git(root / "b", "commit", "-q", "--allow-empty", "-m", "2")
            git(root / "b", "push", "-q")
            git(root / "a", "fetch", "-q")
            check = gitguard.verify(root / "a", before)
        self.assertTrue(check["ok"], check)
        self.assertEqual(len(check["warnings"]), 1)


if __name__ == "__main__":
    unittest.main()


try:
    import watchdog  # noqa: F401
    HAVE_WATCHDOG = True
except ImportError:
    HAVE_WATCHDOG = False


class LiveUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.repo = Path(self.temp.name).resolve()
        self.workflow = ReviewWorkflow(self.repo, "codex", directory=self.repo / "queue")

    def tearDown(self):
        self.temp.cleanup()

    @unittest.skipUnless(HAVE_WATCHDOG, "needs watchdog")
    def test_broker_stops_for_reexec_when_a_newer_version_is_installed(self):
        broker = self.workflow.broker
        broker.GONE_CHECK_SECONDS = 0
        with patch("herdr_cocla.broker.version", return_value="1.0"), \
             patch.object(broker, "_installed_version", return_value="1.1"), \
             patch.object(broker, "_verify_session"), patch.object(broker, "_recover"):
            broker.serve()
        self.assertTrue(broker.upgraded)
        binding = json.loads(broker.binding_file.read_text())
        self.assertEqual((binding["state"], binding["stop_reason"]), ("restarting", "upgraded"))

    @unittest.skipUnless(HAVE_WATCHDOG, "needs watchdog")
    def test_same_version_keeps_serving_until_stopped(self):
        broker = self.workflow.broker
        broker.GONE_CHECK_SECONDS = 0
        calls = []

        def installed():
            calls.append(1)
            if len(calls) > 2:  # then ask it to stop the normal way
                instance = json.loads(broker.binding_file.read_text())["instance"]
                atomic_json(broker.stop_file(instance), {"instance": instance})
            return "1.0"

        with patch("herdr_cocla.broker.version", return_value="1.0"), \
             patch.object(broker, "_installed_version", side_effect=installed), \
             patch.object(broker, "_verify_session"), patch.object(broker, "_recover"):
            broker.serve()
        self.assertFalse(broker.upgraded)
        self.assertEqual(json.loads(broker.binding_file.read_text())["state"], "stopped")

    def test_a_restarting_broker_is_not_dead(self):
        for path in (self.workflow.broker.inbox, self.workflow.broker.results):
            path.mkdir(parents=True, exist_ok=True)
        atomic_json(self.workflow.broker.inbox / "review-0.json", {"id": "review-0", "task": "x"})
        atomic_json(self.workflow.broker.binding_file, {"state": "restarting"})
        self.assertEqual(self.workflow.request_state("review-0")["state"], "queued")
        atomic_json(self.workflow.broker.binding_file, {"state": "stopped"})
        self.assertEqual(self.workflow.request_state("review-0")["state"], "broker_dead")

    def test_restart_all_restarts_running_brokers_and_skips_the_rest(self):
        from herdr_cocla import review

        home = self.repo / "home"
        for name, repo, running in (("a-codex", self.repo, True), ("b-muse", self.repo, False),
                                    ("c-opus", self.repo / "gone", True)):
            queue = home / "herdr-cocla-reviews" / name
            queue.mkdir(parents=True)
            atomic_json(queue / ".broker-binding.json", {"repo": str(repo), "session": name})
            (queue / ("running" if running else "idle")).touch()
        with patch.object(review.Path, "home", return_value=home), \
             patch.object(review.ReviewBroker, "is_running", lambda broker: (broker.directory / "running").exists()), \
             patch.object(review.ReviewWorkflow, "restart", return_value={"ok": True, "broker_terminal": "t9"}) as restarted:
            result = review.restart_all(Mock(), timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual([entry.get("result", entry.get("broker_terminal")) for entry in result["queues"]],
                         ["t9", "not_running", "repo_missing: use herdr-cocla stop"])
        restarted.assert_called_once()
