from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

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
        from pathlib import Path
        HcClient().start("reviewer", Path("/work"), "claude")
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], "claude")
        self.assertNotIn("-p", argv)
        self.assertNotIn("--print", argv)


if __name__ == "__main__":
    unittest.main()
