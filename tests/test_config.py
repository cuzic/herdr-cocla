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
            expected = Config(
                retention_days=14, repair_invalid_result=False,
                codex_args=["-c", 'example="日本語 🎉"', "line\nnext", "\x7f"],
            )
            expected.save(path)
            self.assertEqual(Config.load(path), expected)

    def test_codex_args_requires_an_array_of_strings(self):
        for args in ("--sandbox workspace-write", ["--sandbox", 7], ["bad\0arg"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Config(codex_args=args).validate()

    def test_worker_args_reject_approval_and_sandbox_bypass(self):
        for key, args in (
            ("codex_worker_args", ["--dangerously-bypass-approvals-and-sandbox"]),
            ("muse_worker_args", ["--yolo"]),
            ("muse_worker_args", ["--disable-sandbox"]),
        ):
            with self.subTest(key=key, args=args), self.assertRaises(ValueError):
                Config(**{key: args}).validate()
        Config(codex_worker_args=["--sandbox", "workspace-write"], muse_worker_args=["--approval-mode", "on-request"]).validate()

    def test_agent_commands_reject_whitespace(self):
        for key in ("codex_command", "muse_command"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                Config(**{key: "muse --yolo"}).validate()

    def test_implement_is_off_by_default_and_its_timeout_is_bounded(self):
        self.assertFalse(Config().implement_enabled)
        for value in (59, 86_401):
            with self.assertRaises(ValueError):
                Config(implement_timeout_seconds=value).validate()
        with self.assertRaises(ValueError):
            Config(implement_enabled="yes").validate()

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

