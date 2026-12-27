"""End to end: herdr-cocla loop → submit → a real broker → delegate → wait, in a real Git worktree.

Only hc (tests/fakes/hc), the worker program and gh are fakes. Needs watchdog (the broker) and Linux.
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import watchdog  # noqa: F401
    HAVE_WATCHDOG = True
except ImportError:
    HAVE_WATCHDOG = False

FAKES = Path(__file__).resolve().parent / "fakes"
SRC = Path(__file__).resolve().parents[1] / "src"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(HAVE_WATCHDOG and sys.platform == "linux", "needs watchdog and Linux")
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name).resolve()
        self.home = root / "home"
        self.home.mkdir()
        config = root / "config.toml"
        config.write_text("implement_enabled = true\n")
        self.env = {
            **os.environ, "HOME": str(self.home), "PATH": f"{FAKES}:{os.environ['PATH']}",
            "PYTHONPATH": str(SRC), "HERDR_COCLA_CONFIG": str(config),
            "HERDR_COCLA_STATE_DIR": str(root / "state"), "FAKE_HC_STATE": str(root / "hc.json"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "HERDR_REVIEW_WAIT_SECONDS": "60",
        }
        self.origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "w1.md").write_text("# Write feature.txt\n")
        (self.repo / ".gitignore").write_text(".loop/\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True, env=self.env)
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "-u", "origin", "main")
        git(self.repo, "remote", "set-head", "origin", "main")
        (self.repo / ".loop").mkdir()
        (self.repo / ".loop" / "queue.json").write_text(json.dumps({"max_parallel": 1, "tasks": [{
            "id": "w1", "spec": "docs/w1.md", "depends_on": [], "targets": ["codex"], "review": "codex",
            "verify": "test -f feature.txt", "protect": ["docs/**"], "allowed_paths": [], "state": "todo",
        }]}))

    def tearDown(self):
        hc = json.loads(Path(self.env["FAKE_HC_STATE"]).read_text()) if Path(self.env["FAKE_HC_STATE"]).exists() else {}
        for item in hc.get("terminals", {}).values():
            if item.get("pid"):
                try:
                    os.killpg(item["pid"], 9)
                except ProcessLookupError:
                    pass
        self.temp.cleanup()

    def cocla(self, *args):
        return subprocess.run([sys.executable, "-P", "-m", "herdr_cocla", *args], capture_output=True, text=True,
                              env=self.env, timeout=120)

    def task(self):
        state = json.loads((self.repo / ".loop" / "state.json").read_text())["tasks"]["w1"]
        return {**json.loads((self.repo / ".loop" / "queue.json").read_text())["tasks"][0], **state}

    def test_the_loop_takes_a_task_to_an_open_pr(self):
        deadline = time.monotonic() + 90
        states = []
        while time.monotonic() < deadline:
            passed = self.cocla("loop", str(self.repo), "--once")
            self.assertEqual(passed.returncode, 0, passed.stderr)
            state = self.task()["state"]
            if not states or states[-1] != state:
                states.append(state)
            if state not in {"todo", "running", "reviewing"}:
                break
            time.sleep(0.5)
        task = self.task()
        self.assertEqual(task["state"], "pr_open", json.dumps(task, indent=2))
        self.assertEqual(states, ["running", "reviewing", "pr_open"])
        self.assertEqual(task["pr"], "https://example.invalid/pr/7")
        self.assertEqual(git(self.origin, "show", "loop-w1:feature.txt"), "done")
        self.assertFalse((self.repo / ".worktrees" / "repo-loop-w1").exists())  # stop --remove-worktree


if __name__ == "__main__":
    unittest.main()
