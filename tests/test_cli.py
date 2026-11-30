from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from contextlib import redirect_stderr
from unittest.mock import patch

from herdr_cocla.cli import main
from herdr_cocla.config import Config


class CliTests(unittest.TestCase):
    @patch("herdr_cocla.cli.doctor", return_value={"ok": True, "checks": []})
    def test_json_is_accepted_after_subcommand(self, mocked_doctor):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["doctor", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().lstrip().startswith("{"))

    def test_json_token_is_not_blindly_removed_from_an_option_value(self):
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as caught:
            main(["session", "start", "--cwd", "--json", "reviewer"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("expected one argument", errors.getvalue())

    @patch("herdr_cocla.cli.Config.load", return_value=Config(codex_args=["--sandbox", "workspace-write"]))
    @patch("herdr_cocla.cli.CoclaService")
    @patch("herdr_cocla.review.ReviewWorkflow")
    def test_launch_uses_saved_args_or_replaces_them_with_the_tail(self, workflow, service, load):
        for args, expected in (
            ([], ["--sandbox", "workspace-write"]),
            (["--", "--json", "-c", 'example="a b"', "--"], ["--json", "-c", 'example="a b"', "--"]),
            (["--"], []),
        ):
            with self.subTest(args=args):
                self.assertEqual(main(["launch", "--no-attach", "--reuse-broker", *args]), 0)
                workflow.return_value.launch.assert_called_with(
                    service.return_value, attach=False, reuse_broker=True, adopt_codex=None, no_attach=True, codex_args=expected,
                    client_command="codex",
                )

    def test_launch_no_longer_offers_a_client_option(self):
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            main(["launch", ".", "muse", "--client", "claude", "--no-attach"])
        self.assertIn("--client", errors.getvalue())

    @patch("herdr_cocla.review.ReviewWorkflow")
    def test_submit_accepts_agent_targets(self, workflow):
        workflow.return_value.submit.return_value = 0
        for target in ("codex", "muse", "opus"):
            with self.subTest(target=target):
                self.assertEqual(main(["submit", ".", target, "Review it"]), 0)
                self.assertEqual(workflow.call_args.args[1], target)
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            main(["submit", ".", "gpt", "Review it"])


if __name__ == "__main__":
    unittest.main()
