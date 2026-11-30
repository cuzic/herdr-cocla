from __future__ import annotations

import json
import os
import subprocess
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from herdr_cocla.broker import ReviewBroker
from herdr_cocla.errors import CoclaError
from herdr_cocla.hc import HcClient
from herdr_cocla.storage import atomic_json, read_json


class ReviewBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        self.broker = ReviewBroker(self.root / "spool", self.root, "sonnet-review")
        self.cli = self.enterContext(patch.object(ReviewBroker, "_cli"))

    def publish(self, request_id, task="Review ADR 0002"):
        atomic_json(self.broker.inbox / f"{request_id}.json", {"id": request_id, "task": task})

    def result(self, request_id):
        return read_json(self.broker.results / f"{request_id}.json")

    def reply(self, *args):
        job_id = args[args.index("--job-id") + 1]
        return {"job_id": job_id, "result": {"status": "completed", "summary": "reviewed"}}

    def test_published_request_uses_pinned_review_arguments_and_preserves_result(self):
        task = '--foo $(touch /tmp/unwanted)\n"quoted"'
        self.cli.side_effect = self.reply
        self.broker.inbox.mkdir(parents=True)
        (self.broker.inbox / ".request.tmp").write_text("{")
        self.broker._scan_requests()
        self.cli.assert_not_called()

        self.publish("review-1", task)
        self.broker._scan_requests()
        reply = self.result("review-1")
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["result"], {"status": "completed", "summary": "reviewed"})
        self.cli.assert_called_once_with(
            "delegate", "--session", "sonnet-review", "--mode", "review",
            "--expect-cwd", str(self.root), "--job-id", reply["job_id"], f"--task={task}",
        )

    def test_implement_request_passes_its_mode_to_delegate(self):
        self.cli.side_effect = self.reply
        atomic_json(self.broker.inbox / "review-2.json", {"id": "review-2", "task": "Fix it", "mode": "implement"})
        self.broker._scan_requests()
        reply = self.result("review-2")
        self.assertTrue(reply["ok"])
        self.cli.assert_called_once_with(
            "delegate", "--session", "sonnet-review", "--mode", "implement",
            "--expect-cwd", str(self.root), "--job-id", reply["job_id"], "--task=Fix it",
        )

    def test_keeps_failure_and_does_not_execute_duplicate(self):
        self.cli.side_effect = CoclaError("not_ready", "Claude terminal is working")
        self.publish("review-1")
        self.broker._scan_requests()
        failure = self.result("review-1")
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["error"]["code"], "not_ready")

        self.publish("review-1", "different prompt")
        self.broker._scan_requests()
        self.assertEqual(self.result("review-1"), failure)
        self.cli.assert_called_once()

    def test_restart_after_interruption_does_not_resend(self):
        self.cli.side_effect = KeyboardInterrupt
        self.publish("review-1")
        with self.assertRaises(KeyboardInterrupt):
            self.broker._scan_requests()
        claim = read_json(self.broker.inflight / "review-1.json")
        self.assertFalse((self.broker.results / "review-1.json").exists())

        restarted = ReviewBroker(self.broker.directory, self.root, "sonnet-review")
        restarted._recover()
        restarted._scan_requests()
        reply = self.result("review-1")
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "interrupted_unknown")
        self.assertEqual(reply["job_id"], claim["job_id"])
        self.assertIn(f"herdr-cocla job recover {claim['job_id']}", reply["recovery"])
        self.cli.assert_called_once()

    def test_verified_preflight_failure_survives_recovery_and_retries(self):
        self.publish("review-1")
        claim = self.broker.inflight / "review-1.json"
        job_id = str(uuid.uuid4())
        atomic_json(claim, {"job_id": job_id})
        with patch.object(self.broker, "_not_sent_reason", return_value="session_busy"):
            self.broker._recover()
        self.assertFalse(claim.exists())
        self.assertTrue((self.broker.inbox / "review-1.json").exists())
        self.assertEqual(self.broker._attempt_history(claim.name)[0]["job_id"], job_id)
        self.broker._scan_requests()
        self.cli.assert_not_called()
        self.cli.side_effect = self.reply
        with patch("herdr_cocla.broker.time.time", return_value=10**12):
            self.broker._scan_requests()
        self.cli.assert_called_once()
        self.assertTrue(self.result("review-1")["ok"])

    def test_queue_head_waits_without_spending_attempts_on_later_requests(self):
        self.publish("a-review")
        self.publish("b-review")
        self.cli.side_effect = CoclaError("session_busy", "busy")
        with patch.object(self.broker, "_not_sent_reason", return_value="session_busy"):
            for now in (100, 101, 103, 107, 115):
                with patch("herdr_cocla.broker.time.time", return_value=now):
                    self.broker._scan_requests()
        self.assertEqual(self.cli.call_count, 5)
        self.assertEqual(len(self.broker._attempt_history("a-review.json")), 5)
        self.assertFalse(self.broker._attempt_history("b-review.json"))
        self.assertFalse((self.broker.results / "a-review.json").exists())

    def test_older_request_wins_even_with_a_later_sorting_name(self):
        self.publish("z-older")
        self.publish("a-newer")
        os.utime(self.broker.inbox / "z-older.json", ns=(100, 100))
        os.utime(self.broker.inbox / "a-newer.json", ns=(200, 200))
        self.cli.side_effect = CoclaError("session_busy", "busy")
        with patch.object(self.broker, "_not_sent_reason", return_value="session_busy"):
            self.broker._scan_requests()
        self.assertEqual(len(self.broker._attempt_history("z-older.json")), 1)
        self.assertFalse(self.broker._attempt_history("a-newer.json"))
        self.cli.side_effect = self.reply
        with patch("herdr_cocla.broker.time.time", return_value=10**12):
            self.broker._scan_requests()
        self.assertTrue(self.result("z-older")["ok"])
        self.assertTrue(self.result("a-newer")["ok"])
        self.assertFalse((self.broker.attempts / "z-older.json").exists())

    def test_republished_request_does_not_inherit_abandoned_retry_deadline(self):
        self.publish("review-1")
        path = self.broker.inbox / "review-1.json"
        self.cli.side_effect = CoclaError("session_busy", "busy")
        with patch.object(self.broker, "_not_sent_reason", return_value="session_busy"):
            with patch("herdr_cocla.broker.time.time", return_value=100):
                self.broker._scan_requests()
            path.unlink()
            self.publish("review-1", "replacement request")
            os.utime(path, ns=(500, 500))
            with patch("herdr_cocla.broker.time.time", return_value=1000):
                self.broker._scan_requests()
        history = self.broker._attempt_history(path.name)
        self.assertEqual(len(history), 1)
        self.assertGreater(history[0]["deadline"], 1000)
        self.assertFalse((self.broker.results / path.name).exists())
        path.unlink()
        self.broker._scan_requests()
        self.assertFalse((self.broker.attempts / path.name).exists())

    def test_stop_request_during_review_leaves_next_request_queued(self):
        self.publish("a-review")
        self.publish("b-review")
        stop = self.broker.stop_file(uuid.uuid4().hex)

        def review(*args):
            atomic_json(stop, {"requested": True})
            return self.reply(*args)

        self.cli.side_effect = review
        self.broker._scan_requests(stop=stop)
        self.cli.assert_called_once()
        self.assertTrue(self.result("a-review")["ok"])
        self.assertTrue((self.broker.inbox / "b-review.json").exists())
        self.assertFalse((self.broker.results / "b-review.json").exists())

    def test_restart_preserves_published_result(self):
        self.cli.side_effect = self.reply
        self.publish("review-1")
        self.broker._scan_requests()
        reply = self.result("review-1")
        atomic_json(self.broker.inflight / "review-1.json", {"job_id": reply["job_id"]})
        self.broker._recover()
        self.assertEqual(self.result("review-1"), reply)
        self.assertFalse((self.broker.inflight / "review-1.json").exists())

    def test_notifications_follow_publication_and_do_not_replay(self):
        self.broker = ReviewBroker(self.broker.directory, self.root, "sonnet-review", notify_terminal="t22", hc=HcClient("fake-hc"))
        delivered = []

        def fake_hc(argv, **kwargs):
            self.assertEqual(argv[0], "fake-hc")
            self.assertEqual(kwargs["timeout"], 5)
            if argv[1] == "get":
                self.assertEqual(argv[2:], ["--json", "t22"])
                return subprocess.CompletedProcess(argv, 0, '{"state":"live"}', "")
            self.assertEqual(argv[:4], ["fake-hc", "send", "--json", "t22"])
            message = argv[4]
            header, result_path = message.split(". Read shared JSON: ", 1)
            _, request, state = header.split()
            request_id = request.removeprefix("id=")
            reply = self.result(request_id)
            self.assertEqual(reply["id"], request_id)
            self.assertEqual(Path(json.loads(result_path)), self.broker.results / f"{request_id}.json")
            self.assertNotIn("private", message)
            delivered.append((request_id, state.removeprefix("status=")))
            return subprocess.CompletedProcess(argv, 0, '{"started":true}', "")

        with patch("herdr_cocla.hc.subprocess.run", side_effect=fake_hc):
            self.cli.side_effect = self.reply
            self.publish("success", "private task")
            self.broker._scan_requests()
            self.cli.side_effect = CoclaError("not_ready", "private error")
            self.publish("failure")
            self.broker._scan_requests()
            for request_id in ("success", "interrupted"):
                atomic_json(self.broker.inflight / f"{request_id}.json", {"job_id": str(uuid.uuid4())})
            self.broker._recover()
            self.broker._recover()
            self.publish("success")
            self.broker._scan_requests()
        self.assertEqual(delivered, [("success", "completed"), ("failure", "failed"), ("interrupted", "interrupted_unknown")])

    @patch("herdr_cocla.hc.subprocess.run")
    def test_closed_terminal_and_send_failure_leave_results_and_continue(self, run):
        self.broker = ReviewBroker(self.broker.directory, self.root, "sonnet-review", notify_terminal="t22", hc=HcClient("fake-hc"))
        self.cli.side_effect = self.reply
        run.side_effect = [
            subprocess.CompletedProcess([], 0, '{"state":"finished"}', ""),
            subprocess.CompletedProcess([], 0, '{"state":"live"}', ""),
            subprocess.CompletedProcess([], 1, "", "private error"),
        ]
        self.publish("a-closed")
        self.publish("b-send-fails")
        self.broker._scan_requests()
        self.assertTrue(self.result("a-closed")["ok"])
        self.assertTrue(self.result("b-send-fails")["ok"])
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["get", "get", "send"])
        self.assertEqual(self.cli.call_count, 2)

    @patch("herdr_cocla.hc.subprocess.run")
    def test_unconfigured_notifications_do_not_call_hc(self, run):
        self.cli.side_effect = self.reply
        self.publish("no-notify")
        self.broker._scan_requests()
        self.assertTrue(self.result("no-notify")["ok"])
        run.assert_not_called()

    def test_notification_target_must_be_a_local_terminal_id(self):
        for address in ("--force", "remote/t22", "", "t22\ncommand"):
            with self.subTest(address=address), self.assertRaises(CoclaError) as raised:
                ReviewBroker(self.broker.directory, self.root, "sonnet-review", notify_terminal=address)
            self.assertEqual(raised.exception.code, "invalid_notify_terminal")

    def test_invalid_requests_are_recorded_without_calling_delegate(self):
        self.broker.inbox.mkdir(parents=True)
        (self.broker.inbox / "broken.json").write_bytes(b"{")
        (self.broker.inbox / "invalid id.json").write_text("{}")
        atomic_json(self.broker.inbox / "wrong-id.json", {"id": "../other", "task": "review"})
        atomic_json(self.broker.inbox / "extra.json", {"id": "extra", "task": "review", "permission": "write"})
        atomic_json(self.broker.inbox / "bad-mode.json", {"id": "bad-mode", "task": "review", "mode": "consult"})
        self.publish("nul", "review\0now")
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.broker.inbox / "pipe.json")
        self.broker._scan_requests()
        self.assertEqual(self.result("broken")["error"]["code"], "invalid_json")
        self.assertEqual(self.result("wrong-id")["error"]["code"], "invalid_request_id")
        self.assertEqual(self.result("extra")["error"]["code"], "invalid_request_fields")
        self.assertEqual(self.result("bad-mode")["error"]["code"], "invalid_mode")
        self.assertEqual(self.result("nul")["error"]["code"], "invalid_task")
        if hasattr(os, "mkfifo"):
            self.assertEqual(self.result("pipe")["error"]["code"], "unsafe_artifact")
        reject, = self.broker.rejected.glob("*.json")
        self.assertEqual(read_json(reject)["filename"], "invalid id.json")
        self.cli.assert_not_called()

    def test_startup_rejects_other_repository_and_finished_session(self):
        for cwd, state, error in (
            (str(self.root / "other"), "live", "session_cwd_mismatch"),
            (str(self.root), "finished", "session_unavailable"),
        ):
            with self.subTest(state=state):
                self.cli.return_value = {"session": {"cwd": cwd, "terminal_state": {"state": state}}}
                with self.assertRaises(CoclaError) as raised:
                    self.broker._verify_session()
                self.assertEqual(raised.exception.code, error)
        self.assertEqual(self.cli.call_args.args, ("session", "show", "sonnet-review"))

    def test_serve_starts_observer_before_scanning_and_rescans_on_publication(self):
        class BoundedEvent(Event):
            def wait(self, timeout=None):
                if not super().wait(timeout=1):
                    raise AssertionError("broker lost the request notification")

        observer = Mock()
        modules = {name: ModuleType(name) for name in (
            "watchdog", "watchdog.events", "watchdog.observers", "watchdog.observers.polling",
        )}
        modules["watchdog.events"].FileSystemEventHandler = object
        modules["watchdog.observers"].Observer = lambda: observer
        modules["watchdog.observers.polling"].PollingObserver = type("PollingObserver", (), {})
        self.publish("queued")

        def delegate(*args):
            if args[0] == "session":
                return {"session": {"cwd": str(self.root), "terminal_state": {"state": "live"}}}
            observer.start.assert_called_once()
            if self.cli.call_count == 2:
                self.publish("during-review")
                handler = observer.schedule.call_args_list[0].args[0]
                handler.on_any_event(SimpleNamespace(
                    event_type="moved",
                    src_path=str(self.broker.inbox / ".temporary"),
                    dest_path=str(self.broker.inbox / "during-review.json"),
                ))
                return self.reply(*args)
            raise KeyboardInterrupt

        self.cli.side_effect = delegate
        with (
            patch.dict("sys.modules", modules),
            patch("herdr_cocla.broker.Event", BoundedEvent),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.broker.serve()
        self.assertTrue(self.result("queued")["ok"])
        self.assertTrue((self.broker.inflight / "during-review.json").exists())
        observer.stop.assert_called_once()
        observer.join.assert_called_once()


class BrokerSubprocessTests(unittest.TestCase):
    @patch("herdr_cocla.broker.subprocess.run")
    def test_cli_passes_literal_arguments_and_preserves_structured_error(self, run):
        job_id = str(uuid.uuid4())
        error = CoclaError("not_ready", "working", details={"job_id": job_id})
        run.return_value = subprocess.CompletedProcess([], 2, "", json.dumps(error.envelope()))
        with self.assertRaises(CoclaError) as raised:
            ReviewBroker._cli("delegate", "--task=$(false)", "--job-id", job_id)
        self.assertEqual(raised.exception.envelope(), error.envelope())
        self.assertEqual(run.call_args.args[0][-5:], ["delegate", "--task=$(false)", "--job-id", job_id, "--json"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))
