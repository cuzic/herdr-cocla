from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from herdr_cocla.errors import CoclaError
from herdr_cocla.review import ReviewWorkflow
from herdr_cocla.storage import atomic_json


class LaunchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.repo = Path(directory).resolve()
        self.workflow = ReviewWorkflow(self.repo, "opus", directory=self.repo / "queue")
        self.service = Mock()
        self.service.live_sessions.return_value = []
        self.service.config.max_live_workers = 8
        self.service.root = self.repo
        self.service.hc.labeled_terminals.return_value = []
        self.service.hc.observe_terminals.return_value = []
        self.service.session_status.return_value = {
            "cwd": str(self.repo), "terminal_state": {"state": "live"},
        }

    @patch("herdr_cocla.review.shutil.which", return_value=None)
    def test_missing_codex_does_not_prepare_claude_or_broker(self, which):
        with self.assertRaises(CoclaError) as raised:
            self.workflow.launch(self.service, attach=False, reuse_broker=False)
        self.assertEqual(raised.exception.code, "codex_not_found")
        self.service.start_session.assert_not_called()
        self.service.hc.run_background.assert_not_called()

    def test_reuses_broker_and_passes_caller_path_to_absolute_codex(self):
        self.service.hc.run_background.return_value = "t32"
        with (
            patch("herdr_cocla.review.shutil.which", side_effect=["/user/bin/codex", "/usr/bin/env"]),
            patch.dict(os.environ, {"PATH": "/user/bin:/usr/bin"}),
            patch.object(self.workflow, "_existing_broker", return_value=True) as running,
            patch.object(self.workflow, "_start_broker") as start,
        ):
            self.workflow.launch(self.service, attach=False, reuse_broker=False, codex_args=["-c", 'example="a b"'])
        running.assert_called_once_with()
        start.assert_not_called()
        self.service.hc.run_background.assert_called_once_with(
            self.repo, ["/usr/bin/env", "PATH=/user/bin:/usr/bin", "/user/bin/codex", "-c", 'example="a b"'],
            label=self.service.hc.labeled_terminals.call_args.args[0],
        )
        self.service.hc.attach.assert_called_once_with("t32")

    def test_plain_launch_starts_broker_when_none_is_running(self):
        with (
            patch("herdr_cocla.review.shutil.which", side_effect=["/user/bin/codex", "/usr/bin/env", "/usr/bin/env"]),
            patch.object(self.workflow, "_existing_broker", return_value=False),
            patch.object(self.workflow, "_start_broker", return_value="t31") as start,
        ):
            self.workflow.launch(self.service, attach=False, reuse_broker=False)
        start.assert_called_once_with(self.service.hc, "/usr/bin/env")
        self.service.start_session.assert_called_once_with(
            self.workflow.broker.session, self.repo, model="opus", reuse_existing=True, observe=True,
        )

    @unittest.skipUnless(os.name == "posix", "broker uses POSIX locks")
    def test_reuses_only_matching_broker_while_lock_is_held(self):
        import fcntl

        broker = self.workflow.broker
        with patch.dict(os.environ, {"HERDR_REVIEW_QUEUE": str(self.repo / "spool")}):
            broker = ReviewWorkflow(self.repo, "opus").broker
        self.workflow.broker = broker
        atomic_json(broker.binding_file, broker.binding())
        self.assertFalse(self.workflow._existing_broker())
        with broker.lock_file.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(self.workflow._existing_broker())
            atomic_json(broker.binding_file, {**broker.binding(), "session": "other"})
            with self.assertRaises(CoclaError) as raised:
                self.workflow._existing_broker()
            self.assertEqual(raised.exception.code, "broker_binding_mismatch")
        self.assertFalse(self.workflow._existing_broker())

    def test_existing_codex_is_attached_without_starting_another(self):
        self.service.hc.labeled_terminals.side_effect = [
            [{"address": "t32", "state": "live"}],
            [{"address": "t32", "state": "live"}],
        ]
        with patch.object(self.workflow, "_prepare_launch"):
            for _ in range(2):
                self.workflow.launch(self.service, attach=False, reuse_broker=False)
        self.service.hc.run_background.assert_not_called()
        self.assertEqual([call.args for call in self.service.hc.attach.call_args_list], [("t32",), ("t32",)])

    def test_adoption_checks_agent_repository_and_live_state(self):
        target = {"cwd": str(self.repo), "state": "live", "status": {"app": "codex"}}
        self.service.hc.get.return_value = target
        with patch.object(self.workflow, "_prepare_launch"):
            self.workflow.launch(self.service, attach=False, reuse_broker=False, adopt_codex="t34")
        self.service.hc.label.assert_called_once_with("t34", self.service.hc.labeled_terminals.call_args.args[0])
        for changed in ({"cwd": "/"}, {"state": "finished"}, {"status": {"app": "bash"}}):
            self.service.hc.get.return_value = {**target, **changed}
            with self.assertRaises(CoclaError):
                self.workflow._find_codex(self.service.hc, "test", "t34")

    def test_codex_worker_terminals_are_never_offered_as_the_codex_client(self):
        workflow = ReviewWorkflow(self.repo, "codex", directory=self.repo / "queue")
        self.service.hc.run_background.return_value = "t40"
        self.service.session.return_value = {"terminal": "t41"}
        # t41 is this target's worker; t42 is a Codex worker of another queue in the same repository.
        self.service._sessions.return_value = {"this": {"terminal": "t41"}, "other": {"terminal": "t42"}}
        self.service.hc.observe_terminals.return_value = [
            {"address": address, "state": "live", "cwd": str(self.repo), "status": {"app": "codex"}}
            for address in ("t41", "t42", "t43")
        ]
        with (
            patch("herdr_cocla.review.shutil.which", side_effect=["/user/bin/codex", "/usr/bin/env"]),
            patch.object(workflow, "_prepare_launch", return_value="t31"),
        ):
            result = workflow.launch(self.service, attach=False, reuse_broker=False, no_attach=True)
        self.assertEqual(result["adoption_candidates"], ["t43"])
        self.assertEqual((result["worker_agent"], result["worker_terminal"], result["codex_terminal"]), ("codex", "t41", "t40"))

    def test_submit_starts_worker_and_broker_once_when_queue_is_idle(self):
        workflow = ReviewWorkflow(self.repo, "muse", directory=self.repo / "queue")
        factory = Mock(return_value=self.service)
        running = [False]

        def prepare(service, attach, reuse_broker):
            running[0] = True
            for path in (workflow.broker.inbox, workflow.broker.results):
                path.mkdir(parents=True, exist_ok=True)
            return "t31"

        with (
            patch.object(workflow.broker, "is_running", side_effect=lambda: running[0]),
            patch.object(workflow, "_prepare_launch", side_effect=prepare) as prepared,
            patch.object(workflow, "_wait", return_value=0),
            patch.dict(os.environ, {"HERDR_REVIEW_WAIT_SECONDS": "0"}),
        ):
            self.assertEqual(workflow.submit("Review it", factory), 0)
            self.assertEqual(workflow.submit("Review again", factory), 0)
        prepared.assert_called_once_with(self.service, attach=False, reuse_broker=False)
        factory.assert_called_once_with()
        self.assertEqual(len(list(workflow.broker.inbox.glob("*.json"))), 2)

    def test_wait_lets_post_job_steps_extend_the_printed_reply(self):
        workflow = ReviewWorkflow(self.repo, "muse", directory=self.repo / "queue")
        workflow.broker.results.mkdir(parents=True)
        (workflow.broker.results / "review-0.json").write_text('{"id": "review-0", "ok": true}')
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = workflow._wait("review-0", 0, lambda reply: {**reply, "ok": False, "verify": []})
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue()), {"id": "review-0", "ok": False, "verify": []})

    def test_submit_without_waiting_prints_how_to_collect(self):
        workflow = ReviewWorkflow(self.repo, "codex", directory=self.repo / "queue")
        workflow.broker.inbox.mkdir(parents=True)
        workflow.broker.results.mkdir(parents=True)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(workflow, "_wait") as waited:
            self.assertEqual(workflow.submit("Review it", wait=False), 0)
        waited.assert_not_called()
        reply = json.loads(output.getvalue())
        self.assertTrue((workflow.broker.inbox / f"{reply['id']}.json").exists())
        self.assertEqual(reply["wait"], ["herdr-cocla", "wait", str(self.repo.resolve()), "codex", reply["id"]])

    def test_submit_without_factory_keeps_requiring_a_queue(self):
        workflow = ReviewWorkflow(self.repo, "muse", directory=self.repo / "queue")
        with patch.dict(os.environ, {"HERDR_REVIEW_WAIT_SECONDS": "0"}), self.assertRaises(CoclaError) as raised:
            workflow.submit("Review it")
        self.assertEqual(raised.exception.code, "queue_unavailable")

    def test_agent_targets_start_matching_worker_sessions(self):
        for target, agent, model in (("codex", "codex", None), ("muse", "muse", "muse-spark-1.3")):
            with self.subTest(target=target):
                workflow = ReviewWorkflow(self.repo, target, directory=self.repo / "queue", worker_model=model)
                self.assertEqual(workflow.broker.session, f"{self.repo.name}-{target}")
                self.service.start_session.reset_mock()
                workflow.prepare_session(self.service, attach=False)
                self.service.start_session.assert_called_once_with(
                    workflow.broker.session, self.repo, model=model, reuse_existing=True, agent=agent,
                )

    def test_default_queue_name_follows_target(self):
        self.assertTrue(str(ReviewWorkflow(self.repo, "muse").broker.directory).endswith(f"{self.repo.name}-muse"))
        with self.assertRaises(CoclaError):
            ReviewWorkflow(self.repo, "gpt")
        with self.assertRaises(CoclaError):
            ReviewWorkflow(self.repo, "codex", worker_model="--yolo")

    def test_duplicate_managed_terminals_fail_without_attaching(self):
        self.service.hc.labeled_terminals.return_value = [{"address": "t34"}, {"address": "t35"}]
        with self.assertRaisesRegex(CoclaError, "t34, t35"):
            self.workflow.launch(self.service, attach=False, reuse_broker=False)
        self.service.hc.attach.assert_not_called()

    def test_parallel_launch_starts_once_and_restarts_after_exit(self):
        from concurrent.futures import ThreadPoolExecutor

        hc = self.service.hc
        terminals = []
        hc.labeled_terminals.side_effect = lambda label: list(terminals)

        def start(repo, command, *, label):
            address = f"t{32 + len(terminals)}"
            terminals.append({"address": address, "state": "live"})
            return address

        hc.run_background.side_effect = start

        def launch():
            self.workflow.launch(self.service, attach=False, reuse_broker=False)

        with (
            patch.object(self.workflow, "_prepare_launch"),
            patch("herdr_cocla.review.shutil.which", side_effect=lambda name, **kw: f"/usr/bin/{name}"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first, second = executor.submit(launch), executor.submit(launch)
            first.result(timeout=5)
            second.result(timeout=5)
            self.assertEqual(hc.run_background.call_count, 1)
            terminals[0]["state"] = "finished"
            launch()
        self.assertEqual(hc.run_background.call_count, 2)
        self.assertEqual([call.args for call in hc.attach.call_args_list], [("t32",), ("t32",), ("t33",)])

    def test_restart_timeout_keeps_instance_addressed_stop_request(self):
        broker = self.workflow.broker
        binding = {**broker.runtime("a" * 32), "state": "ready"}
        atomic_json(broker.binding_file, binding)
        self.service.start_session.return_value = {"terminal": "t20"}
        with (
            patch.object(broker, "is_running", return_value=True),
            patch.object(self.workflow, "_start_broker") as start,
        ):
            result = self.workflow.restart(self.service, timeout=0)
        self.assertTrue(result["timed_out"])
        self.assertTrue(broker.stop_file(binding["instance"]).exists())
        start.assert_not_called()

    def test_no_attach_reports_existing_terminal(self):
        self.service.hc.labeled_terminals.return_value = [{"address": "t32", "state": "live"}]
        with patch.object(self.workflow, "_prepare_launch", return_value="t31"):
            result = self.workflow.launch(self.service, attach=False, reuse_broker=False, no_attach=True)
        self.assertEqual(result["codex_terminal"], "t32")
        self.assertEqual(result["broker_terminal"], "t31")
        self.assertEqual(result["codex_action"], "reused")
        self.service.hc.attach.assert_not_called()

    def test_managed_codex_uses_foreground_when_launcher_is_env(self):
        hc = self.service.hc
        hc.labeled_terminals.return_value = [
            {"address": "t32", "state": "live", "cwd": str(self.repo), "agent": "env"},
        ]
        hc.get.return_value = {
            "state": "live", "cwd": str(self.repo), "status": None,
            "foreground": {"name": "codex", "cwd": str(self.repo)},
        }
        self.assertEqual(self.workflow._find_codex(hc, "test", None), "t32")
        hc.get.return_value["foreground"]["cwd"] = "/"
        with self.assertRaisesRegex(CoclaError, "no longer a live Codex"):
            self.workflow._find_codex(hc, "test", None)

    def test_start_timeout_bounds_herdr_poll_and_reports_terminal(self):
        hc = self.service.hc
        hc.run_background.return_value = "t42"
        hc.get.return_value = {"state": "live"}
        with (
            patch("herdr_cocla.review.BROKER_START_TIMEOUT", 0.1),
            patch("herdr_cocla.review.time.monotonic", side_effect=[10, 10.05, 10.1, 10.11]),
            patch("herdr_cocla.review.time.sleep"),
        ):
            with self.assertRaises(CoclaError) as raised:
                self.workflow._start_broker(hc, "/usr/bin/env")
        self.assertEqual(raised.exception.code, "broker_start_timeout")
        self.assertEqual(raised.exception.details["broker_terminal"], "t42")
        self.assertLessEqual(hc.get.call_args.kwargs["timeout"], 0.1)
