from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from herdr_cocla.errors import CoclaError
from herdr_cocla.hc import HcClient


class HcClientTests(unittest.TestCase):
    @patch("herdr_cocla.hc.subprocess.run")
    def test_send_wait_uses_argv_wait_and_no_idle_if(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"ok": True}), "")
        HcClient().send_wait("t24", "review", 30)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["hc", "send", "--json"])
        self.assertIn("--wait", argv)
        self.assertNotIn("--if", argv)
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    @patch("herdr_cocla.hc.subprocess.run")
    def test_start_invokes_plain_interactive_claude(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"address": "t1"}), "")
        HcClient().start("reviewer", Path("/work"), "claude")
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], "claude")
        self.assertNotIn("-p", argv)
        self.assertNotIn("--print", argv)

    @patch("herdr_cocla.hc.subprocess.run")
    def test_start_appends_agent_arguments(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, '{"address":"t1"}', "")
        HcClient().start("reviewer", Path("/work"), "codex", model="gpt-5.5", extra_args=["--add-dir", "/state/jobs"])
        self.assertEqual(run.call_args.args[0][-6:], ["--", "codex", "--model", "gpt-5.5", "--add-dir", "/state/jobs"])

    @patch("herdr_cocla.hc.subprocess.run")
    def test_start_passes_model_to_interactive_claude(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, '{"address":"t1"}', "")
        HcClient().start("reviewer", Path("/work"), "claude", model="opus")
        self.assertEqual(run.call_args.args[0][-4:], ["--", "claude", "--model", "opus"])
        self.assertIn("--no-notify", run.call_args.args[0])
        # Workers are shared; they must not end with the agent that happened to start them.
        self.assertIn("--no-parent", run.call_args.args[0])

    @patch("herdr_cocla.hc.subprocess.run")
    def test_start_diagnoses_core_access_errors_after_warnings(self, run):
        for message in (
            "cannot start core: Read-only file system (os error 30)",
            "cannot connect to core: Operation not permitted (os error 1)",
        ):
            with self.subTest(message=message):
                error = json.dumps({"error": {"message": message, "hint": "check the core log"}})
                run.return_value = subprocess.CompletedProcess([], 5, "", f"hc: systemd warning\n{error}\n")
                with self.assertRaises(CoclaError) as raised:
                    HcClient().start("reviewer", Path("/work"), "claude")
                failure = raised.exception
                self.assertEqual(failure.code, "hc_failed")
                self.assertTrue(failure.message.startswith(message))
                self.assertIn("regular local terminal", failure.message)
                self.assertEqual(failure.details["hc_hint"], "check the core log")

    @patch("herdr_cocla.hc.subprocess.run")
    def test_other_start_errors_keep_original_message(self, run):
        error = json.dumps({"error": {"message": "unknown option"}})
        run.return_value = subprocess.CompletedProcess([], 2, error, "")
        with self.assertRaisesRegex(CoclaError, "^unknown option$"):
            HcClient().start("reviewer", Path("/work"), "claude")


if __name__ == "__main__":
    unittest.main()
