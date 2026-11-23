from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from herdr_cocla.config import Config


class ConfigTests(unittest.TestCase):
    def test_round_trip(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            expected = Config(retention_days=14, repair_invalid_result=False)
            expected.save(path)
            self.assertEqual(Config.load(path), expected)

    def test_unknown_key_is_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text("surprise = 1\n")
            with self.assertRaises(ValueError):
                Config.load(path)

    def test_claude_command_rejects_flags_and_whitespace(self):
        for command in ("claude -p", "claude --print", "claude --dangerously-skip-permissions"):
            config = Config(claude_command=command)
            with self.assertRaises(ValueError):
                config.validate()

    def test_unsupported_context_budget_is_rejected(self):
        with self.assertRaises(ValueError):
            Config(max_context_percent=80).validate()


if __name__ == "__main__":
    unittest.main()

