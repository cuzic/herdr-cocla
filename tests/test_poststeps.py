import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from herdr_cocla import gitguard
from herdr_cocla.poststeps import apply

MESSAGE = "Add b\n\nCo-Authored-By: Someone <someone@example.com>\n"


class PostStepsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.remote = root / "remote.git"
        self.repo = root / "repo"
        self.run_git(root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.run_git(root, "clone", "-q", str(self.remote), str(self.repo))
        (self.repo / "a.txt").write_text("one\n")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "init")
        self.git("push", "-q", "-u", "origin", "main")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def run_git(cwd, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def git(self, *args):
        return self.run_git(self.repo, *args)

    def job(self, edit=True, ok=True):
        """A reply as the broker publishes it, with a real Git check around a simulated worker."""
        before = gitguard.snapshot(self.repo)
        if edit:
            (self.repo / "b.txt").write_text("two\n")
        check = gitguard.verify(self.repo, before)
        return {"id": "review-x", "ok": ok, "job_id": "j", "result": {"status": "completed", "git_check": check}}

    def apply(self, reply, verify=(), message=MESSAGE, push=False, timeout=60):
        with patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}):
            return apply(reply, self.repo, verify=list(verify), message=message, push=push, timeout=timeout)

    def test_verify_commit_and_push(self):
        with patch.dict(os.environ, {"CARGO_BUILD_JOBS": "3"}):
            reply = self.apply(self.job(), verify=['test "$CARGO_BUILD_JOBS" = 3', "echo ran; test -f b.txt"], push=True)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual([entry["exit_code"] for entry in reply["verify"]], [0, 0])
        self.assertEqual(reply["verify"][1]["output_tail"], "ran")
        self.assertEqual(reply["commit"]["files"], ["b.txt"])
        self.assertEqual(reply["commit"]["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("log", "-1", "--format=%B"), MESSAGE.strip())
        self.assertEqual(reply["push"], {"ok": True, "remote_ref": "origin/main", "error": None})
        self.assertEqual(self.run_git(self.remote, "rev-parse", "main"), reply["commit"]["sha"])

    def test_failed_verify_stops_and_leaves_changes_uncommitted(self):
        head = self.git("rev-parse", "HEAD")
        reply = self.apply(self.job(), verify=["echo bad; exit 3", "touch never"], push=True)
        self.assertFalse(reply["ok"])
        self.assertEqual(len(reply["verify"]), 1)
        self.assertEqual(reply["verify"][0]["exit_code"], 3)
        self.assertNotIn("commit", reply)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "?? b.txt")
        self.assertEqual(reply["result"]["status"], "completed")  # the worker's own result is kept

    def test_verify_timeout_fails(self):
        reply = self.apply(self.job(), verify=["sleep 30"], timeout=1)
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["verify"][0]["timed_out"])
        self.assertNotIn("commit", reply)

    def test_no_changes(self):
        reply = self.apply(self.job(edit=False), push=True)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["commit"], {"no_changes": True, "sha": None, "files": []})
        self.assertNotIn("push", reply)

    def test_rejected_push_is_reported_without_pull(self):
        other = Path(self.temp.name) / "other"
        self.run_git(Path(self.temp.name), "clone", "-q", str(self.remote), str(other))
        (other / "c.txt").write_text("three\n")
        self.run_git(other, "add", "c.txt")
        self.run_git(other, "commit", "-q", "-m", "other")
        self.run_git(other, "push", "-q")
        head = self.git("rev-parse", "HEAD")
        reply = self.apply(self.job(), push=True)
        self.assertFalse(reply["ok"])
        self.assertFalse(reply["push"]["ok"])
        self.assertTrue(reply["push"]["error"])
        self.assertEqual(self.git("rev-parse", "HEAD~1"), head)  # committed locally, nothing merged
        self.assertNotEqual(self.run_git(self.remote, "rev-parse", "main"), reply["commit"]["sha"])

    def test_push_without_upstream_sets_one(self):
        self.git("switch", "-q", "-c", "feature")
        reply = self.apply(self.job(), push=True)
        self.assertTrue(reply["push"]["ok"], reply)
        self.assertEqual(reply["push"]["remote_ref"], "origin/feature")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "feature@{upstream}"), "origin/feature")

    def test_worktree_changed_after_check_is_not_committed(self):
        reply = self.job()
        (self.repo / "late.txt").write_text("from a later job\n")
        reply = self.apply(reply)
        self.assertFalse(reply["ok"])
        self.assertIn("changed after the Git check", reply["post_steps_error"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_verify_that_rewrites_a_changed_file_blocks_the_commit(self):
        reply = self.apply(self.job(), verify=["echo reformatted > b.txt"])
        self.assertFalse(reply["ok"])
        self.assertIn("changed after the Git check", reply["post_steps_error"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
        self.assertEqual(self.git("status", "--porcelain"), "?? b.txt")

    def test_upstream_that_looks_like_an_option_is_refused(self):
        self.git("config", "branch.main.remote", "--receive-pack=touch pwned")
        reply = self.apply(self.job(), push=True)
        self.assertFalse(reply["push"]["ok"])
        self.assertFalse((self.repo / "pwned").exists())

    def test_timeout_does_not_hang_on_a_process_that_left_the_group(self):
        reply = self.apply(self.job(), verify=["setsid sleep 30 & sleep 30"], timeout=1)
        self.assertTrue(reply["verify"][0]["timed_out"])
        self.assertLess(reply["verify"][0]["duration_s"], 20)

    def test_failed_job_skips_every_step(self):
        reply = self.apply(self.job(ok=False), verify=["touch ran"])
        self.assertEqual(reply["post_steps_skipped"], "job_failed")
        self.assertFalse((self.repo / "ran").exists())

    def test_review_result_is_refused(self):
        reply = self.apply({"id": "review-x", "ok": True, "result": {"status": "completed"}}, verify=["true"])
        self.assertFalse(reply["ok"])


if __name__ == "__main__":
    unittest.main()
