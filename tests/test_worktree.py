import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from herdr_cocla.errors import CoclaError
from herdr_cocla.gitguard import changes, ensure_worktree, snapshot, verify


class EnsureWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.repo = Path(self.temp.name) / "proj"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "init")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, cwd=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def test_creates_then_reuses_a_nested_excluded_worktree(self):
        path = ensure_worktree(self.repo, "feat-a")
        self.assertEqual(path, self.repo.resolve() / ".worktrees" / "proj-feat-a")
        self.assertEqual(self.git("symbolic-ref", "HEAD", cwd=path), "refs/heads/feat-a")
        self.assertEqual(changes(self.repo), [])  # the main checkout stays clean
        self.assertEqual(ensure_worktree(self.repo, "feat-a"), path)
        self.assertEqual(ensure_worktree(path, "feat-a"), path)  # also from inside a worktree

    def test_a_left_over_answer_directory_neither_dirties_nor_breaks_a_continuation(self):
        path = ensure_worktree(self.repo, "feat-c")
        before = snapshot(path)
        (path / "a.txt").write_text("two\n")
        check = verify(path, before)
        (path / ".herdr-cocla-j1").mkdir()
        (path / ".herdr-cocla-j1" / "result.json").write_text("{}")  # a timed-out job's answer
        snapshot(path, check)  # continuing: no continue_mismatch
        (path / "a.txt").write_text("one\n")
        snapshot(path)  # clean but for the answer: no worktree_dirty

    def test_worktree_started_from_a_worktree_branches_at_its_head(self):
        first = ensure_worktree(self.repo, "one")
        (first / "b.txt").write_text("two\n")
        self.git("add", "b.txt", cwd=first)
        self.git("commit", "-q", "-m", "b", cwd=first)
        second = ensure_worktree(first, "two")
        self.assertEqual(second.parent, self.repo.resolve() / ".worktrees")
        self.assertTrue((second / "b.txt").exists())

    def test_base_and_existing_branches(self):
        self.git("branch", "old")
        self.assertTrue(ensure_worktree(self.repo, "old").is_dir())
        self.git("branch", "other")
        with self.assertRaises(CoclaError) as raised:
            ensure_worktree(self.repo, "other", "main")
        self.assertEqual(raised.exception.code, "branch_exists")
        self.assertTrue(ensure_worktree(self.repo, "fresh", "main").is_dir())

    def test_bad_names_are_refused_before_git_runs(self):
        for name in ("-x", "a/b", "a..b", "x.lock", "", "a b", "Fix", "a.b", "x" * 32):
            with self.subTest(name=name), self.assertRaises(CoclaError):
                ensure_worktree(self.repo, name)
        with self.assertRaises(CoclaError):
            ensure_worktree(self.repo, "ok", "--upload-pack=x")
        self.assertFalse((self.repo / ".worktrees").exists())


if __name__ == "__main__":
    unittest.main()
