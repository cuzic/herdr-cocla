"""Job durations and rate limits, ownerless stale locks, queue directory cleanup."""
import fcntl
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from herdr_cocla.config import Config
from herdr_cocla.errors import CoclaError
from herdr_cocla.review import cleanup_queues
from herdr_cocla.service import CoclaService
from herdr_cocla.storage import atomic_json, terminal_lock

from test_service import FakeHc


class P2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_jobs_show_duration_and_rate_limits(self):
        service = CoclaService(self.root, Config(), FakeHc())
        job = service.jobs / "0193f3f0-0000-7000-8000-000000000000"
        job.mkdir(parents=True)
        atomic_json(job / "request.json", {"job_id": job.name, "created_at": "2026-12-27T00:00:00Z",
                                           "completed_at": "2026-12-27T00:01:30.5Z", "rate_limits": {"x": 1}})
        listed = service.list_jobs()[0]
        self.assertEqual((listed["duration_seconds"], listed["rate_limits"]), (90.5, {"x": 1}))
        instance = "b" * 32
        atomic_json(self.root / "claude-observations" / instance / "StatusLine.json",
                    {"rate_limits": {"five_hour": {"used_percentage": 40}}})
        self.assertEqual(service._rate_limits({"claude_instance": instance}),
                         {"five_hour": {"used_percentage": 40}})

    def test_an_ownerless_lock_expires_after_a_minute(self):
        lock = self.root / "locks" / "t1.lock"
        lock.mkdir(parents=True)
        with self.assertRaises(CoclaError):
            with terminal_lock(self.root, "t1"):
                pass
        old = time.time() - 120
        os.utime(lock, (old, old))
        with terminal_lock(self.root, "t1"):
            pass
        self.assertFalse(lock.exists())

    def test_idle_queues_of_removed_repositories_are_removed(self):
        reviews = self.root / "herdr-cocla-reviews"
        repo = self.root / "repo"
        repo.mkdir()
        for name, bound, pending in (("gone", self.root / "removed", False), ("busy", self.root / "removed", True),
                                     ("live", repo, False)):
            atomic_json(reviews / name / ".broker-binding.json", {"repo": str(bound), "session": f"{name}-codex"})
            (reviews / name / "requests").mkdir()
            if pending:
                atomic_json(reviews / name / "requests" / "review-0.json", {"id": "review-0", "task": "t"})
        (reviews / "notaqueue").mkdir()
        with patch("pathlib.Path.home", return_value=self.root):
            self.assertEqual(cleanup_queues(30), [])  # a repository gone just now may come back
            old = time.time() - 2 * 86400
            for path in [*reviews.rglob("*"), *reviews.iterdir()]:
                os.utime(path, (old, old), follow_symlinks=False)
            self.assertEqual(cleanup_queues(30), ["gone"])
            busy = os.open(reviews / "live" / ".control.lock", os.O_CREAT | os.O_RDWR)
            fcntl.flock(busy, fcntl.LOCK_EX)  # a broker being started
            try:
                self.assertEqual(cleanup_queues(1), [])
            finally:
                os.close(busy)
        self.assertEqual(sorted(p.name for p in reviews.iterdir()), ["busy", "live", "notaqueue"])


if __name__ == "__main__":
    unittest.main()
