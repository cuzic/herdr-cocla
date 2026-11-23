from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from herdr_cocla.config import Config
from herdr_cocla.hc import HcClient
from herdr_cocla.service import CoclaService
from herdr_cocla.storage import utc_now


@unittest.skipUnless(os.environ.get("HERDR_COCLA_LIVE_TERMINAL"), "opt-in live hc test")
class LiveHcCompatibilityTests(unittest.TestCase):
    def test_resting_claude_has_supported_semantic_status(self):
        terminal = os.environ["HERDR_COCLA_LIVE_TERMINAL"]
        current = HcClient().get(terminal)
        status = current.get("status")
        state = status.get("state") if isinstance(status, dict) else status
        self.assertIn(state, {"idle", "done"}, f"expected a resting Claude terminal, got {state!r}")

    @unittest.skipUnless(os.environ.get("HERDR_COCLA_LIVE_DELEGATE"), "opt-in live delegation test")
    def test_real_interactive_delegation_produces_validated_artifact(self):
        terminal = os.environ["HERDR_COCLA_LIVE_TERMINAL"]
        with TemporaryDirectory() as directory:
            service = CoclaService(Path(directory), Config(send_timeout_seconds=300))
            service._save_sessions(
                {
                    "live": {
                        "name": "live",
                        "terminal": terminal,
                        "cwd": str(Path.cwd()),
                        "created_at": utc_now(),
                        "jobs_completed": 0,
                    }
                }
            )
            response = service.delegate(
                "live",
                "consult",
                "Return a concise confirmation that this live protocol probe completed. Do not inspect or modify project files.",
            )
            self.assertTrue(response["ok"])
            self.assertEqual(response["result"]["status"], "completed")
            if os.name != "nt":
                artifact = service.jobs / response["job_id"] / "result.json"
                self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
