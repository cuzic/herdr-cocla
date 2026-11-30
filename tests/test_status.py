import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from herdr_cocla.errors import CoclaError
import hashlib
import os

from herdr_cocla.status import format_status, project_status
from herdr_cocla.storage import atomic_json


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("herdr_cocla.status.Path.home", return_value=self.root))
        self.queue = self.root / "herdr-cocla-reviews" / "example-opus"
        self.repo = str(self.root / "example")
        (self.queue / "requests").mkdir(parents=True)
        (self.queue / "inflight").mkdir()

    def test_matches_live_broker_without_touching_binding_permissions(self):
        binding = self.queue / ".broker-binding.json"
        atomic_json(binding, {
            "schema": 2, "pid": 123, "queue": str(self.queue), "repo": self.repo,
            "session": "example-opus", "state": "ready", "instance": "a" * 32,
        })
        binding.chmod(0o640)
        terminal = {
            "address": "t1", "state": "live", "pid": 123,
            "argv": ["herdr-cocla", "broker", "--directory", str(self.queue),
                     "--repo", self.repo, "--session", "example-opus"],
        }
        with patch("herdr_cocla.status.HcClient.observe_terminals", return_value=[terminal]):
            result = project_status(self.root / "state", [self.queue])
        self.assertTrue(result["ok"])
        row, = result["queues"]
        self.assertEqual(row["broker_state"], "ready")
        self.assertEqual(row["broker_terminal"], "t1")
        self.assertEqual(row["queue_sources"], ["default", "explicit", "herdr"])
        self.assertEqual(binding.stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.queue / ".broker.lock").exists())
        self.assertFalse((self.root / "state").exists())

    def test_preserves_partial_data_when_core_is_unavailable(self):
        with patch("herdr_cocla.status.HcClient.observe_terminals",
                   side_effect=CoclaError("hc_unavailable", "core unavailable")):
            result = project_status(self.root, [])
        self.assertTrue(result["partial"])
        row, = result["queues"]
        self.assertEqual(row["broker_state"], "unknown")
        self.assertEqual(row["pending"], 0)
        self.assertEqual(result["errors"][0]["reason"], "hc_unavailable")

    def test_reports_worker_agent_and_any_client(self):
        atomic_json(self.queue / ".broker-binding.json", {
            "schema": 2, "pid": 123, "queue": str(self.queue), "repo": self.repo,
            "session": "example-codex", "state": "ready", "instance": "a" * 32,
        })
        state = self.root / "state"
        atomic_json(state / "sessions.json", {"version": 1, "sessions": {"example-codex": {
            "name": "example-codex", "agent": "codex", "terminal": "t2", "cwd": self.repo,
        }}})
        key = hashlib.sha256(os.fsencode(self.repo)).hexdigest()
        terminals = [
            {"address": "t1", "state": "live", "pid": 123, "argv": [
                "herdr-cocla", "broker", "--directory", str(self.queue), "--repo", self.repo, "--session", "example-codex"]},
            {"address": "t2", "state": "live", "cwd": self.repo, "status": {"app": "codex", "state": "idle"}},
            {"address": "t3", "state": "live", "cwd": self.repo, "labels": {"herdr-cocla-codex": key}},
        ]
        with patch("herdr_cocla.status.HcClient.observe_terminals", return_value=terminals):
            result = project_status(state, [self.queue])
        row, = result["queues"]
        self.assertEqual(row["worker_agent"], "codex")
        self.assertEqual(row["claude_status"], "idle")
        self.assertEqual(row["client_terminals"], [{"agent": "codex", "terminal": "t3"}])
        self.assertEqual(row["codex_terminals"], ["t3"])
        line = format_status(result)
        self.assertIn("codex=example-codex/idle", line)
        self.assertIn("client=codex:t3", line)
        self.assertNotIn("observation=", line)
