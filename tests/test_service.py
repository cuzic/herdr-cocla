from __future__ import annotations

import json
import tomllib
import threading
import time
import unittest
import os
import re
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import subprocess

from herdr_cocla.config import Config
from herdr_cocla.errors import CoclaError
from herdr_cocla.service import _codex_trust, CoclaService
from herdr_cocla.service import doctor
from herdr_cocla.storage import atomic_json, terminal_lock


class FakeHc:
    def __init__(self):
        self.terminals = {}
        self.sent = []
        self.on_send = None

    APPS = {"claude": "claude-code", "codex": "codex", "muse": "muse"}

    def start(self, name, cwd, claude_command, *, model=None, extra_args=()):
        if not isinstance(claude_command, str):
            claude_command = Path(claude_command[-1]).name
        address = f"t{len(self.terminals) + 1}"
        self.started = getattr(self, "started", []) + [(claude_command, model, list(extra_args))]
        app = self.APPS.get(claude_command, "claude-code")
        self.terminals[address] = {"state": "live", "status": {"app": app, "state": "done"}, "turn": 0}
        return {"address": address}

    def read(self, terminal):
        return {"text": "Hooks need review\n> Continue without trusting"}

    def get(self, terminal):
        if terminal not in self.terminals:
            raise CoclaError("hc_failed", "missing terminal")
        return dict(self.terminals[terminal])

    def send_wait(self, terminal, prompt, timeout):
        self.sent.append((terminal, prompt))
        app = self.terminals[terminal]["status"]["app"]
        self.terminals[terminal]["status"] = {"app": app, "state": "working"}
        if self.on_send:
            self.on_send(terminal, prompt, len(self.sent))
        self.terminals[terminal]["turn"] += 1
        self.terminals[terminal]["status"] = {"app": app, "state": "done"}
        return {"started": True, "wait": {"turn": self.terminals[terminal]["turn"]}}

    def kill(self, terminal):
        self.terminals[terminal]["state"] = "finished"

    def server_status(self):
        return {
            "pid": 1234,
            "core": {"id": "core-1"},
            "holder": {"pid": 1235, "instance": "holder-1"},
        }

    def interrupt(self, terminal):
        return {"outcome": "stopped"}

    def attach(self, terminal):
        return None


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fake = FakeHc()
        self.service = CoclaService(self.root, Config(send_timeout_seconds=10), self.fake)
        self.session = self.service.start_session("reviewer", self.root)
        self.codex_home = patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex-home")})
        self.codex_home.start()

    def tearDown(self):
        self.codex_home.stop()
        self.temp.cleanup()

    def _write_result(self, prompt, *, job_id=None):
        match = re.search(r"(?:Job ID: |job )([0-9a-f-]{36})", prompt, re.IGNORECASE)
        self.assertIsNotNone(match)
        prompt_job_id = match.group(1)
        request_path = self.service.jobs / prompt_job_id / "request.json"
        request = json.loads(request_path.read_text())
        actual = job_id or request["job_id"]
        atomic_json(
            Path(request["result_path"]),
            {
                "protocol_version": 1,
                "job_id": actual,
                "status": "completed",
                "completed_at": "2026-11-22T00:00:01Z",
                "summary": "looks good",
                "findings": [],
                "questions": [],
                "files_changed": [],
                "verification": [],
                "error": None,
            },
        )

    def test_session_stop_ends_the_worker_and_forgets_it_but_not_while_it_works(self):
        terminal = self.session["terminal"]
        self.fake.terminals[terminal]["status"] = {"app": "claude-code", "state": "working"}
        with self.assertRaises(CoclaError) as raised:
            self.service.stop_session("reviewer")
        self.assertEqual(raised.exception.code, "session_busy")
        self.fake.terminals[terminal]["status"] = {"app": "claude-code", "state": "idle"}
        self.assertEqual(self.service.stop_session("reviewer")["stopped"], "reviewer")
        self.assertEqual(self.fake.terminals[terminal]["state"], "finished")
        self.assertEqual(self.service.list_sessions(), [])

    def test_idle_workers_in_removed_directories_are_stopped(self):
        gone = self.root / "gone"
        gone.mkdir()
        old = self.service.start_session("old", gone)
        gone.rmdir()
        busy_dir = self.root / "busy"
        busy_dir.mkdir()
        busy = self.service.start_session("busy", busy_dir)
        busy_dir.rmdir()
        self.fake.terminals[busy["terminal"]]["status"] = {"app": "claude-code", "state": "working"}
        self.service.start_session("next", self.root)  # starting a worker sweeps them too
        self.assertEqual(self.fake.terminals[old["terminal"]]["state"], "finished")
        self.assertEqual(self.fake.terminals[busy["terminal"]]["state"], "live")
        self.assertEqual(sorted(s["name"] for s in self.service.list_sessions()), ["busy", "next", "reviewer"])
        self.fake.terminals[busy["terminal"]]["status"] = {"app": "claude-code", "state": "done"}
        self.assertEqual(self.service.cleanup()["sessions_stopped"], ["busy"])

    def test_session_stop_refuses_a_pending_job_and_a_broker_session(self):
        job = self.root / "jobs" / "00000000-0000-4000-8000-000000000003"
        job.mkdir()
        terminal = self.session["terminal"]
        (job / "request.json").write_text(json.dumps({"job_id": job.name, "session": "reviewer", "terminal": terminal,
                                                      "state": "running"}))
        with self.assertRaises(CoclaError) as raised:
            self.service.stop_session("reviewer")
        self.assertEqual((raised.exception.code, raised.exception.details["jobs"]), ("session_busy", [job.name]))
        (job / "request.json").write_text(json.dumps({"job_id": job.name, "session": "reviewer", "state": "finished"}))
        queue = self.root / "home" / "herdr-cocla-reviews" / "reviewer"
        queue.mkdir(parents=True)
        (queue / ".broker-binding.json").write_text(json.dumps({"session": "reviewer"}))
        with patch.dict(os.environ, {"HOME": str(self.root / "home")}):
            with self.assertRaises(CoclaError) as raised:
                self.service.stop_session("reviewer")
            self.assertEqual(raised.exception.code, "broker_session")
            (queue / ".broker-binding.json").write_text(json.dumps({"session": "reviewer", "state": "stopped"}))
            (job / "request.json").write_text(json.dumps({"job_id": job.name, "session": "reviewer", "terminal": "t0",
                                                          "state": "interrupted_unknown"}))  # an earlier worker's
            self.assertEqual(self.service.stop_session("reviewer")["stopped"], "reviewer")

    def test_the_sweep_leaves_a_renamed_worker_and_survives_hc_errors(self):
        gone = self.root / "gone"
        gone.mkdir()
        old = self.service.start_session("old", gone)
        gone.rmdir()
        with self.assertRaises(CoclaError):  # the name now runs another worker
            self.service.stop_session("old", orphan_terminal="t99")
        self.assertEqual(self.fake.terminals[old["terminal"]]["state"], "live")

        def fail(terminal):
            raise CoclaError("hc_failed", "core restarting", details={"hc_kind": "unavailable"})

        self.fake.kill = fail
        self.service.start_session("next", self.root)  # a failing sweep does not stop the start
        self.assertEqual(self.service.cleanup()["sessions_stopped"], [])
        self.assertIn("old", [s["name"] for s in self.service.list_sessions()])

    def test_a_core_restart_during_the_send_stays_running(self):
        def restart(terminal, prompt, count):
            raise CoclaError("hc_failed", "the core is restarting",
                             details={"hc_kind": "unavailable", "hc_hint": "run it again once it has restarted"})

        self.fake.on_send = restart
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("reviewer", "review", "review it", job_id="00000000-0000-4000-8000-000000000002")
        self.assertEqual(raised.exception.code, "hc_failed")
        request = json.loads((self.root / "jobs" / "00000000-0000-4000-8000-000000000002" / "request.json").read_text())
        self.assertEqual(request["state"], "running")  # it may have been typed: delivery unknown

    def test_a_send_that_typed_nothing_is_not_sent_and_not_ready(self):
        def refuse(terminal, prompt, count):
            raise CoclaError("hc_failed", "t1 is still starting: its output has not settled",
                             details={"hc_kind": "unavailable", "hc_hint": "nothing was typed"})

        self.fake.on_send = refuse
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("reviewer", "review", "review it", job_id="00000000-0000-4000-8000-000000000001")
        self.assertEqual(raised.exception.code, "not_ready")
        request = json.loads((self.root / "jobs" / "00000000-0000-4000-8000-000000000001" / "request.json").read_text())
        self.assertEqual((request["state"], request["error_code"]), ("not_sent", "not_ready"))

    def test_delegate_returns_validated_result(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "review", "Review this")
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["summary"], "looks good")
        self.assertIn("do not modify", self.fake.sent[0][1])

    def test_explicit_job_id_is_recoverable_and_cannot_be_reused(self):
        job_id = str(uuid.uuid4())
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "review", "Review this", job_id=job_id, expected_cwd=self.root)
        self.assertEqual(response["job_id"], job_id)
        self.assertEqual(self.service.get_job(job_id)["result"], response["result"])
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("reviewer", "review", "Review again", job_id=job_id)
        self.assertEqual(raised.exception.code, "job_exists")
        self.assertEqual(len(self.fake.sent), 1)

    def test_delegate_checks_expected_repository_before_dispatch(self):
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("reviewer", "review", "Review this", expected_cwd=self.root / "other")
        self.assertEqual(raised.exception.code, "session_cwd_mismatch")
        self.assertEqual(self.fake.sent, [])

    def test_session_reuse_keeps_live_terminal_and_replaces_finished_terminal(self):
        self.assertEqual(self.service.start_session("reviewer", self.root, reuse_existing=True), self.session)
        terminal = self.session["terminal"]
        self.fake.terminals[terminal]["state"] = "finished"
        replacement = self.service.start_session("reviewer", self.root, model="opus", reuse_existing=True)
        self.assertNotEqual(replacement["terminal"], terminal)

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_worker_gets_result_directory_and_worker_args(self, which):
        self.service.config.codex_worker_args = ["--sandbox", "workspace-write"]
        record = self.service.start_session("codex-review", self.root, model="gpt-5.5", agent="codex")
        self.assertEqual(record["agent"], "codex")
        self.assertNotIn("observation", record)
        self.assertEqual(self.fake.started[-1], (
            "codex", "gpt-5.5", ["--sandbox", "workspace-write", "--add-dir", str(self.service.jobs),
                                 "-c", f'projects={{"{self.root.resolve()}"={{trust_level="trusted"}}}}', "-c", "check_for_update_on_startup=false"],
        ))
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("codex-review", "review", "Review this")
        self.assertEqual(response["result"]["summary"], "looks good")
        self.assertIn("interactive Codex session", self.fake.sent[-1][1])
        self.assertEqual(self.service.get_job(response["job_id"])["request"]["agent"], "codex")

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_worker_defaults_to_workspace_write_and_rejects_read_only(self, which):
        self.service.start_session("codex-a", self.root, agent="codex")
        self.assertEqual(self.fake.started[-1][2], ["--sandbox", "workspace-write", "--add-dir", str(self.service.jobs),
                                                    "-c", f'projects={{"{self.root.resolve()}"={{trust_level="trusted"}}}}', "-c", "check_for_update_on_startup=false"])
        self.service.config.codex_worker_args = ["-c", "check_for_update_on_startup=true"]  # the owner's wins
        self.service.start_session("codex-c", self.root, agent="codex")
        self.assertNotIn("check_for_update_on_startup=false", self.fake.started[-1][2])
        self.service.config.codex_worker_args = ["-s", "read-only"]
        with self.assertRaises(CoclaError) as raised:
            self.service.start_session("codex-b", self.root, agent="codex")
        self.assertEqual(raised.exception.code, "invalid_worker_args")

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_worker_uses_muse_command_without_extra_directory(self, which):
        self.service.config.muse_command = "muse"
        self.service.start_session("muse-review", self.root, agent="muse", observe=True)
        self.assertEqual(self.fake.started[-1], ("muse", None, ["--trust-workspace"]))
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        self.service.delegate("muse-review", "review", "Review this")
        self.assertIn("interactive Muse Code session", self.fake.sent[-1][1])

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_trust_names_the_main_checkout_of_a_worktree_and_yields_to_the_owner(self, which):
        repo = self.root / "repo"
        repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"], ["worktree", "add", "-q", "wt"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True)
        self.service.start_session("codex-wt", repo / "wt", agent="codex")
        trust = self.fake.started[-1][2][self.fake.started[-1][2].index("-c") + 1]
        wt, main = (repo / "wt").resolve(), repo.resolve()
        self.assertEqual(trust, f'projects={{"{wt}"={{trust_level="trusted"}}, "{main}"={{trust_level="trusted"}}}}')
        self.assertEqual(tomllib.loads(trust)["projects"][str(main)], {"trust_level": "trusted"})
        self.service.config.codex_worker_args = ["-c", "projects={}"]  # the owner's wins
        self.service.start_session("codex-own", repo, agent="codex")
        self.assertEqual(sum(arg.startswith("projects") for arg in self.fake.started[-1][2]), 1)

    def test_codex_trust_reads_back_as_toml_for_unusual_paths_and_keeps_the_owner_entries(self):
        config = self.root / "codex-home" / "config.toml"
        config.parent.mkdir()
        config.write_text('[projects."/elsewhere"]\ntrust_level = "trusted"\n', encoding="utf-8")
        for name in ('quo"te', "back\\slash", "日本語", "絵文字😀"):
            folder = self.root / name
            folder.mkdir()
            projects = tomllib.loads(_codex_trust(folder, config))["projects"]
            self.assertEqual(projects[str(folder.resolve())], {"trust_level": "trusted"})
            self.assertNotIn("/elsewhere", projects)  # unrelated entries stay out of the argument

    def test_codex_parent_and_symlinked_entries_count(self):
        config = self.root / "codex-home" / "config.toml"
        config.parent.mkdir()
        child = self.root / "parent" / "child"
        child.mkdir(parents=True)
        config.write_text(f'[projects.{json.dumps(str(self.root.resolve() / "parent"))}]\ntrust_level = "trusted"\n')
        projects = tomllib.loads(_codex_trust(child, config))["projects"]
        self.assertEqual(set(projects), {str(self.root.resolve() / "parent"), str(child.resolve())})
        link = self.root / "link"
        link.symlink_to(child)
        config.write_text(f'[projects.{json.dumps(str(link))}]\ntrust_level = "untrusted"\n')
        self.assertIsNone(_codex_trust(child, config))

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_directory_the_owner_did_not_trust_gets_no_override(self, which):
        config = self.root / "codex-home" / "config.toml"
        config.parent.mkdir()
        config.write_text(f'[projects.{json.dumps(str(self.root.resolve()))}]\ntrust_level = "untrusted"\n')
        self.assertIsNone(_codex_trust(self.root, config))
        self.service.start_session("codex-untrusted", self.root, agent="codex")
        self.assertFalse(any(arg.startswith("projects") for arg in self.fake.started[-1][2]))

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_owner_projects_in_one_argument_wins(self, which):
        self.service.config.codex_worker_args = ["-cprojects={}"]
        self.service.start_session("codex-joined", self.root, agent="codex")
        self.assertEqual(sum("projects" in arg for arg in self.fake.started[-1][2]), 1)

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_dialog_text_is_ignored_while_the_status_is_known(self, which):
        session = self.service.start_session("muse-known", self.root, agent="muse")
        self.fake.terminals[session["terminal"]]["status"] = {"app": "muse", "state": "working"}
        self.fake.read = lambda t: {"text": "Review plugin hooks\n3. Continue without trusting"}
        self.fake.keys = lambda *a: self.fail("pressed a key while the status was known")
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("muse-known", "review", "Review this")
        self.assertEqual(caught.exception.code, "not_ready")

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_still_without_status_after_esc_fails_closed(self, which):
        session = self.service.start_session("muse-stuck", self.root, agent="muse")
        self.fake.terminals[session["terminal"]]["status"] = None
        self.fake.read = lambda t: {"text": "Review plugin hooks\n3. Continue without trusting"}
        self.fake.keys = lambda *a: None
        with patch.object(self.service, "_decline_hooks", wraps=lambda t, a: CoclaService._decline_hooks(self.service, t, a, wait=0)):
            with self.assertRaises(CoclaError) as caught:
                self.service.delegate("muse-stuck", "review", "Review this")
        self.assertEqual(caught.exception.code, "agent_status_unavailable")

    def test_muse_dialog_quoted_in_earlier_output_is_not_answered(self):
        self.fake.read = lambda t: {"text": "Review plugin hooks / Continue without trusting\n" + "later line\n" * 20}
        self.fake.keys = lambda *a: self.fail("answered a dialog that is no longer on screen")
        self.assertFalse(self.service._decline_hooks(self.session["terminal"], "muse", wait=0))

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_hook_dialog_is_declined_and_the_job_goes_ahead(self, which):
        session = self.service.start_session("muse-hooks", self.root, agent="muse")
        terminal = session["terminal"]
        self.fake.terminals[terminal]["status"] = None
        self.fake.read = lambda t: {"text": "Review plugin hooks\n4 new or changed hooks need your trust.\n"
                                            "1. Review hooks 2. Trust all and continue 3. Continue without trusting"}

        def keys(t, *pressed):
            self.fake.pressed = (t, pressed)
            self.fake.terminals[t]["status"] = {"app": "muse", "state": "idle"}
        self.fake.keys = keys
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        self.assertTrue(self.service.delegate("muse-hooks", "review", "Review this")["ok"])
        self.assertEqual(self.fake.pressed, (terminal, ("esc",)))

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_hook_dialog_as_a_loop_worker_showed_it_is_declined(self, which):
        # `hc read` of a Muse Code 1.5.5 loop worker that stopped here (trust_prompt), blank rows included.
        screen = ("Review plugin hooks\n4 new or changed hooks need your trust.\n"
                  "Hooks run commands on your machine when their event matches.\n"
                  "Approval follows the declaration, including after script updates.\n" + "\n" * 11 +
                  "\u27e9 1. Review hooks\n  2. Trust all and continue\n  3. Continue without trusting\n"
                  "Up/Down to choose, Enter to confirm. Esc continues without trusting.\n" + "\n" * 90)
        session = self.service.start_session("muse-loop", self.root, agent="muse")
        self.fake.terminals[session["terminal"]]["status"] = None
        self.fake.read = lambda t: {"text": screen}
        pressed = []

        def keys(t, *k):
            pressed.append(k)
            self.fake.terminals[t]["status"] = {"app": "muse", "state": "idle"}
        self.fake.keys = keys
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        self.assertTrue(self.service.delegate("muse-loop", "review", "Review this")["ok"])
        self.assertEqual(pressed, [("esc",)])  # never Enter: "Trust all" would save trust for every Muse session

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_codex_hook_dialog_is_declined_and_the_job_goes_ahead(self, which):
        # `hc read` of the Codex 0.180.0 review worker that stopped ooxml-rs du13 (trust_prompt).
        screen = ("  Hooks need review\n  3 hooks are new or changed.\n"
                  "  Hooks can run outside the sandbox after you trust them.\n\n\n"
                  "\u203a 1. Review hooks\n  2. Trust all and continue\n"
                  "  3. Continue without trusting (hooks won't run)\n\n  enter confirm \u00b7 esc skip\n" + "\n" * 90)
        session = self.service.start_session("codex-hooks", self.root, agent="codex")
        self.fake.terminals[session["terminal"]]["status"] = None
        self.fake.read = lambda t: {"text": screen}
        pressed = []

        def keys(t, *k):
            pressed.append(k)
            self.fake.terminals[t]["status"] = {"app": "codex", "state": "idle"}
        self.fake.keys = keys
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        self.assertTrue(self.service.delegate("codex-hooks", "review", "Review this")["ok"])
        self.assertEqual(pressed, [("esc",)])  # never Enter: "Trust all" would trust them for every session

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_hook_dialog_on_a_codex_worker_is_not_answered(self, which):
        session = self.service.start_session("codex-other", self.root, agent="codex")
        self.fake.terminals[session["terminal"]]["status"] = None
        self.fake.read = lambda t: {"text": "Review plugin hooks\n3. Continue without trusting"}
        self.fake.keys = lambda *a: self.fail("answered another agent's dialog")
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("codex-other", "review", "Review this")
        self.assertEqual(caught.exception.code, "agent_status_unavailable")

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_unknown_muse_dialogs_are_not_answered(self, which):
        screens = {
            "sign-in": "Sign in to Muse Code\n1. Sign in with browser\n2. Use an API key\nEsc to quit",
            "update": "Muse Code 1.6.0 is available\n1. Update now\n2. Skip\nEsc continues without updating",
            "other trust": "Trust this folder?\n1. Trust\n2. Continue without trusting",
        }
        for kind, screen in screens.items():
            with self.subTest(kind):
                session = self.service.start_session(f"muse-{kind.replace(' ', '-')}", self.root, agent="muse")
                self.fake.terminals[session["terminal"]]["status"] = None
                self.fake.read = lambda t, screen=screen: {"text": screen}
                self.fake.keys = lambda *a: self.fail(f"pressed a key at the {kind} screen")
                with self.assertRaises(CoclaError) as caught:
                    self.service.delegate(session["name"], "review", "Review this")
                self.assertEqual(caught.exception.code, "agent_status_unavailable")
                self.assertIn(screen, caught.exception.details["screen_untrusted"])  # shown to the owner

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_other_muse_startup_screens_still_fail_closed(self, which):
        session = self.service.start_session("muse-other", self.root, agent="muse")
        self.fake.terminals[session["terminal"]]["status"] = None
        self.fake.keys = lambda *a: self.fail("pressed a key at an unknown screen")
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("muse-other", "review", "Review this")
        self.assertEqual(caught.exception.code, "agent_status_unavailable")

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_worker_trust_flag_is_not_duplicated(self, which):
        self.service.config.muse_worker_args = ["--trust-workspace", "--model", "x"]
        self.service.start_session("muse-review", self.root, agent="muse")
        self.assertEqual(self.fake.started[-1][2], ["--trust-workspace", "--model", "x"])

    @patch("herdr_cocla.service.shutil.which", return_value=None)
    def test_missing_worker_executable_fails_before_hc(self, which):
        with self.assertRaises(CoclaError) as raised:
            self.service.start_session("codex-review", self.root, agent="codex")
        self.assertEqual(raised.exception.code, "codex_not_found")
        self.assertEqual(len(self.fake.terminals), 1)

    def test_session_reuse_refuses_a_different_agent(self):
        with self.assertRaises(CoclaError) as raised:
            self.service.start_session("reviewer", self.root, reuse_existing=True, agent="codex")
        self.assertEqual(raised.exception.code, "session_agent_mismatch")

    def test_delegate_refuses_terminal_running_another_agent(self):
        self.fake.terminals[self.session["terminal"]]["status"] = {"app": "codex", "state": "idle"}
        with self.assertRaises(CoclaError) as raised:
            self.service.delegate("reviewer", "review", "Review this")
        self.assertEqual(raised.exception.code, "agent_mismatch")
        self.assertEqual(self.fake.sent, [])

    def test_accounting_failure_never_hides_validated_result(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        original = self.service._record_completed_job
        self.service._record_completed_job = lambda name, job_id: (_ for _ in ()).throw(
            CoclaError("session_busy", "registry busy")
        )
        response = self.service.delegate("reviewer", "review", "Review this")
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["status"], "completed")
        self.assertEqual(response["warnings"][0]["code"], "session_accounting_deferred")
        self.service._record_completed_job = original
        recovered = self.service.recover_jobs(response["job_id"])
        self.assertTrue(recovered["jobs"][0]["changed"])
        self.assertTrue(self.service.get_job(response["job_id"])["request"]["session_accounted"])
        self.assertEqual(self.service._sessions()["reviewer"]["jobs_completed"], 1)

    def test_wrong_job_id_is_rejected_after_one_repair(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt, job_id=str(__import__("uuid").uuid4()))
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("reviewer", "review", "Review this")
        self.assertEqual(caught.exception.code, "protocol_incomplete")
        self.assertEqual(len(self.fake.sent), 2)

    def test_unknown_agent_status_fails_closed(self):
        self.fake.terminals[self.session["terminal"]]["status"] = None
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("reviewer", "consult", "Question")
        self.assertEqual(caught.exception.code, "agent_status_unavailable")
        self.assertIn(f"hc read {self.session['terminal']}", caught.exception.message)
        self.assertIn("Hooks need review", caught.exception.details["screen_untrusted"])
        self.assertEqual(self.fake.sent, [])

    def test_done_agent_status_is_ready(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "consult", "Question")
        self.assertTrue(response["ok"])

    def test_terminal_lock_refuses_second_owner(self):
        with terminal_lock(self.root, "t1"):
            with self.assertRaises(CoclaError) as caught:
                with terminal_lock(self.root, "t1"):
                    pass
        self.assertEqual(caught.exception.code, "session_busy")

    def test_result_path_is_derived_from_job_id(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "investigate", "Investigate")
        loaded = self.service.get_job(response["job_id"])
        self.assertEqual(loaded["result"]["job_id"], response["job_id"])
        self.assertEqual(__import__("uuid").UUID(response["job_id"]).version, 7)
        if os.name != "nt":
            mode = (self.service.jobs / response["job_id"] / "result.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_cancel_completed_job_does_not_interrupt_or_relabel(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "review", "Review")
        cancelled = self.service.cancel_job(response["job_id"])
        self.assertTrue(cancelled["already_completed"])
        self.assertEqual(self.service.get_job(response["job_id"])["request"]["state"], "finished")

    def test_cancel_pending_job_marks_cancelled(self):
        job_id = str(__import__("uuid").uuid4())
        directory = self.service.jobs / job_id
        directory.mkdir()
        atomic_json(
            directory / "request.json",
            {
                "job_id": job_id,
                "terminal": self.session["terminal"],
                "state": "running",
            },
        )
        response = self.service.cancel_job(job_id)
        self.assertTrue(response["cancel_requested"])
        self.assertEqual(self.service.get_job(job_id)["request"]["state"], "cancelled")

    def test_recover_different_core_never_resubmits(self):
        job_id = str(__import__("uuid").uuid4())
        directory = self.service.jobs / job_id
        directory.mkdir()
        atomic_json(
            directory / "request.json",
            {
                "job_id": job_id,
                "terminal": self.session["terminal"],
                "state": "running",
                "core_generation": {"pid": 999},
            },
        )
        response = self.service.recover_jobs(job_id)
        self.assertEqual(response["jobs"][0]["state"], "interrupted_unknown")
        self.assertEqual(self.fake.sent, [])

    def test_recover_takes_a_late_result_after_unknown_delivery(self):
        job_id = str(__import__("uuid").uuid4())
        directory = self.service.jobs / job_id
        directory.mkdir()
        atomic_json(directory / "request.json", {"job_id": job_id, "terminal": self.session["terminal"],
                                                 "state": "interrupted_unknown", "core_generation": {"pid": 999}})
        self.assertFalse(self.service.recover_jobs(job_id)["jobs"][0]["changed"])  # nothing yet
        atomic_json(directory / "result.json", {"protocol_version": 1, "job_id": job_id, "status": "completed",
                                                "summary": "late", "findings": [], "questions": [],
                                                "files_changed": [], "verification": []})
        self.fake.terminals[self.session["terminal"]]["status"] = "working"
        outcome = self.service.recover_jobs(job_id)["jobs"][0]  # written mid-turn: not checked yet
        self.assertEqual((outcome["state"], outcome["changed"], outcome["worker"]), ("interrupted_unknown", False, "working"))
        self.fake.terminals[self.session["terminal"]]["status"] = "idle"
        self.assertEqual(self.service.recover_jobs(job_id)["jobs"][0]["state"], "finished")
        self.assertEqual(self.service.get_job(job_id)["result"]["summary"], "late")

    def test_recover_skips_job_with_live_terminal_lock(self):
        job_id = str(__import__("uuid").uuid4())
        directory = self.service.jobs / job_id
        directory.mkdir()
        atomic_json(
            directory / "request.json",
            {
                "job_id": job_id,
                "terminal": self.session["terminal"],
                "state": "running",
                "core_generation": self.service._core_generation(),
            },
        )
        with terminal_lock(self.root, self.session["terminal"]):
            response = self.service.recover_jobs(job_id)
        self.assertTrue(response["jobs"][0]["active"])
        self.assertFalse(response["jobs"][0]["changed"])
        self.assertEqual(self.service.get_job(job_id)["request"]["state"], "running")

    def test_recover_does_not_recount_legacy_finished_job(self):
        job_id = str(__import__("uuid").uuid4())
        directory = self.service.jobs / job_id
        directory.mkdir()
        atomic_json(
            directory / "request.json",
            {
                "job_id": job_id,
                "terminal": self.session["terminal"],
                "session": "reviewer",
                "state": "finished",
            },
        )
        sessions = self.service._sessions()
        sessions["reviewer"]["jobs_completed"] = 1
        self.service._save_sessions(sessions)
        response = self.service.recover_jobs(job_id)
        self.assertFalse(response["jobs"][0]["changed"])
        self.assertEqual(self.service._sessions()["reviewer"]["jobs_completed"], 1)

    def test_stale_terminal_lock_is_reclaimed(self):
        lock = self.root / "locks" / "t1.lock"
        lock.mkdir(parents=True)
        atomic_json(lock / "owner.json", {"pid": 999_999_999, "acquired_at": "old"})
        with terminal_lock(self.root, "t1"):
            owner = json.loads((lock / "owner.json").read_text())
            self.assertEqual(owner["pid"], os.getpid())

    def test_session_job_budget_fails_closed(self):
        sessions = self.service._sessions()
        sessions["reviewer"]["jobs_completed"] = 1
        self.service._save_sessions(sessions)
        self.service.config.max_session_jobs = 1
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("reviewer", "review", "Review")
        self.assertEqual(caught.exception.code, "recycle_required")

    def test_sequential_jobs_never_share_results(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        first = self.service.delegate("reviewer", "review", "First")
        second = self.service.delegate("reviewer", "review", "Second")
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertEqual(self.service.get_job(first["job_id"])["result"]["job_id"], first["job_id"])
        self.assertEqual(self.service.get_job(second["job_id"])["result"]["job_id"], second["job_id"])

    def test_parallel_terminals_have_distinct_artifacts(self):
        self.service.start_session("second", self.root)
        errors = []
        responses = []
        write_guard = threading.Lock()

        def write_current(terminal, prompt, count):
            job_id = prompt.split("Job ID: ", 1)[1].splitlines()[0]
            request = json.loads((self.service.jobs / job_id / "request.json").read_text())
            with write_guard:
                atomic_json(
                    Path(request["result_path"]),
                    {
                        "protocol_version": 1,
                        "job_id": job_id,
                        "status": "completed",
                        "completed_at": "2026-11-22T00:00:01Z",
                        "summary": terminal,
                        "findings": [], "questions": [], "files_changed": [], "verification": [], "error": None,
                    },
                )

        self.fake.on_send = write_current

        def run(name):
            try:
                responses.append(self.service.delegate(name, "review", name))
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(name,)) for name in ("reviewer", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len({response["job_id"] for response in responses}), 2)


class DoctorTests(unittest.TestCase):
    class FakeDoctorHc:
        def version(self):
            return "hc 0.1.19"

    def test_doctor_warns_on_routing_override_and_names_authorities(self):
        completed = __import__("subprocess").CompletedProcess(["claude", "--version"], 0, "2.1.330\n", "")
        from unittest.mock import patch
        with patch("herdr_cocla.service.shutil.which", side_effect=lambda name: f"/bin/{name}"), \
             patch("herdr_cocla.service.subprocess.run", return_value=completed), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "set"}, clear=True):
            response = doctor(Config(), self.FakeDoctorHc())
        self.assertFalse(response["ok"])
        routing = next(check for check in response["checks"] if check["name"] == "billing_routing_environment")
        self.assertTrue(routing["warning"])
        self.assertIn("/status", response["notice"])
        self.assertIn("/usage", response["notice"])

    def test_doctor_passes_without_optional_agents(self):
        completed = __import__("subprocess").CompletedProcess(["claude", "--version"], 0, "2.1.330\n", "")
        from unittest.mock import patch
        which = lambda name: None if name in ("codex", "muse") else f"/bin/{name}"
        with patch("herdr_cocla.service.shutil.which", side_effect=which), \
             patch("herdr_cocla.service.subprocess.run", return_value=completed), \
             patch.dict(os.environ, {}, clear=True):
            response = doctor(Config(), self.FakeDoctorHc())
        self.assertTrue(response["ok"])
        for check in response["checks"]:
            self.assertTrue(check["ok"], check)
            self.assertEqual(bool(check.get("warning")), check["name"] in ("codex", "muse"))


if __name__ == "__main__":
    unittest.main()



class ImplementTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "init")
        self.fake = FakeHc()
        self.service = CoclaService(self.root / "state", Config(send_timeout_seconds=10, implement_enabled=True), self.fake)
        self.service.start_session("impl", self.repo)

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True,
        )

    def worker(self, action):
        def on_send(terminal, prompt, count):
            action()
            ServiceTests._write_result(self, prompt)
        self.fake.on_send = on_send

    def test_edits_pass_and_observed_files_are_reported(self):
        def edit():
            (self.repo / "a.txt").write_text("two\n")
            (self.repo / "new.txt").write_text("new\n")
        self.worker(edit)
        response = self.service.delegate("impl", "implement", "Change a.txt")
        result = response["result"]
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["git_check"]["ok"])
        self.assertEqual(result["files_changed_observed"], ["a.txt", "new.txt"])
        self.assertIn("Policy: implement", self.fake.sent[-1][1])
        self.assertIn("worktree_write", json.dumps(self.service.get_job(response["job_id"])["request"]))
        self.assertTrue(self.service.get_job(response["job_id"])["result"]["git_check"]["ok"])
        self.assertTrue(self.service.wait_job(response["job_id"], 1)["result"]["git_check"]["ok"])

    def test_commit_by_worker_fails_the_job(self):
        def commit():
            (self.repo / "a.txt").write_text("two\n")
            self.git("commit", "-q", "-am", "worker commit")
        self.worker(commit)
        result = self.service.delegate("impl", "implement", "Change a.txt")["result"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["code"], "git_state_changed")
        self.assertEqual(result["error"]["worker_status"], "completed")
        self.assertIn("HEAD moved", result["error"]["message"])

    def test_staging_and_branch_switch_fail_the_job(self):
        def stage_and_switch():
            (self.repo / "a.txt").write_text("two\n")
            self.git("add", "a.txt")
            self.git("switch", "-q", "-c", "other")
        self.worker(stage_and_switch)
        result = self.service.delegate("impl", "implement", "Change a.txt")["result"]
        self.assertEqual(result["status"], "failed")
        message = result["error"]["message"]
        self.assertIn("branch changed", message)
        self.assertIn("staged", message)

    def test_dirty_worktree_is_refused_before_sending(self):
        (self.repo / "a.txt").write_text("dirty\n")
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("impl", "implement", "Change a.txt")
        self.assertEqual(caught.exception.code, "worktree_dirty")
        self.assertEqual(self.fake.sent, [])

    def test_session_must_be_the_worktree_root(self):
        (self.repo / "sub").mkdir()
        self.service.start_session("impl-sub", self.repo / "sub")
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("impl-sub", "implement", "Change a.txt")
        self.assertEqual(caught.exception.code, "not_worktree_root")

    def test_implement_is_off_by_default(self):
        self.service.config.implement_enabled = False
        with self.assertRaises(CoclaError) as caught:
            self.service.delegate("impl", "implement", "Change a.txt")
        self.assertEqual(caught.exception.code, "implement_disabled")
        self.assertEqual(self.fake.sent, [])

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_result_is_written_in_the_worktree_and_moved_out(self, which):
        self.service.start_session("impl-muse", self.repo, agent="muse")
        seen = {}

        def edit():
            (self.repo / "a.txt").write_text("two\n")
            request = json.loads(next(self.service.jobs.glob("*/request.json")).read_text())
            seen["dir"] = Path(request["workspace_result_dir"])
            seen["created"] = seen["dir"].is_dir()
        self.worker(edit)
        response = self.service.delegate("impl-muse", "implement", "Change a.txt")
        result = response["result"]
        self.assertTrue(seen["created"])
        self.assertEqual(seen["dir"].parent, self.repo)
        self.assertFalse(seen["dir"].exists())
        self.assertTrue(result["git_check"]["ok"])
        self.assertEqual(result["files_changed_observed"], ["a.txt"])
        self.assertTrue((self.service.jobs / response["job_id"] / "result.json").exists())
        self.assertIn("inside the worktree only so that your sandbox can write it", self.fake.sent[-1][1])

    @patch("herdr_cocla.service.shutil.which", side_effect=lambda name, **kw: f"/opt/bin/{name}")
    def test_muse_review_result_stays_in_the_jobs_directory(self, which):
        self.service.start_session("impl-muse", self.repo, agent="muse")
        self.worker(lambda: None)
        response = self.service.delegate("impl-muse", "review", "Review")
        request = self.service.get_job(response["job_id"])["request"]
        self.assertNotIn("workspace_result_dir", request)
        self.assertTrue(request["result_path"].startswith(str(self.service.jobs)))

    def test_result_written_after_the_turn_ended_is_awaited(self):
        # The worker backgrounds its tests and ends the turn; the result comes in a later turn.
        self.service.LATE_RESULT_POLL_SECONDS = 0
        self.worker(lambda: (self.repo / "a.txt").write_text("two\n"))
        on_send = self.fake.on_send
        pending = {}
        self.fake.on_send = lambda terminal, prompt, count: pending.setdefault("prompt", prompt)
        original_get = self.fake.get
        calls = {"n": 0}

        def get(terminal):
            calls["n"] += 1
            if calls["n"] == 3:
                on_send(terminal, pending["prompt"], 1)
            return original_get(terminal)
        self.fake.get = get
        result = self.service.delegate("impl", "implement", "Change a.txt")["result"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.fake.sent), 1)  # no repair prompt

    def test_idle_worker_without_result_gets_the_repair_prompt_after_the_grace(self):
        self.service.LATE_RESULT_POLL_SECONDS = 0
        self.service.config.implement_idle_grace_seconds = 0
        prompts = []

        def on_send(terminal, prompt, count):
            prompts.append(prompt)
            if count == 2:
                ServiceTests._write_result(self, prompts[0])
        self.fake.on_send = on_send
        result = self.service.delegate("impl", "implement", "Change a.txt")["result"]
        self.assertEqual(result["status"], "completed")
        self.assertIn("RESULT REPAIR", prompts[1])

    def test_sandbox_residue_is_removed_and_kept_out_of_the_check(self):
        (self.repo / ".sl").mkdir()
        (self.repo / ".sl" / ".tbh-sandbox-mountpoint.1").write_text("")

        def edit():
            (self.repo / "a.txt").write_text("two\n")
            for name in (".hg", ".muse"):
                (self.repo / name).mkdir()
                (self.repo / name / ".tbh-sandbox-mountpoint.42").write_text("")
            (self.repo / ".eden").mkdir()
            (self.repo / ".eden" / "real.txt").write_text("keep\n")
        self.worker(edit)
        response = self.service.delegate("impl", "implement", "Change a.txt")
        check = response["result"]["git_check"]
        request = self.service.get_job(response["job_id"])["request"]
        self.assertEqual(request["git_before"]["sandbox_residue_removed"], [".sl"])
        self.assertEqual(check["sandbox_residue_removed"], [".hg", ".muse"])
        self.assertFalse((self.repo / ".hg").exists())
        self.assertEqual(check["files_changed"], [".eden/real.txt", "a.txt"])

    def test_review_prompt_stays_read_only(self):
        self.worker(lambda: None)
        self.service.delegate("impl", "review", "Review")
        self.assertIn("Policy: read-only", self.fake.sent[-1][1])
