from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from contextlib import redirect_stderr
from unittest.mock import patch

from herdr_cocla.cli import main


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


if __name__ == "__main__":
    unittest.main()
