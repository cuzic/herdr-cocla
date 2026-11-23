from __future__ import annotations

import json
import threading
import time
import unittest
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from herdr_cocla.config import Config
from herdr_cocla.errors import CoclaError
from herdr_cocla.service import CoclaService
from herdr_cocla.service import doctor
from herdr_cocla.storage import atomic_json, terminal_lock


class FakeHc:
    def __init__(self):
        self.terminals = {}
        self.sent = []
        self.on_send = None

    def start(self, name, cwd, claude_command):
        address = f"t{len(self.terminals) + 1}"
        self.terminals[address] = {"state": "live", "status": {"app": "claude-code", "state": "done"}, "turn": 0}
        return {"address": address}

    def get(self, terminal):
        if terminal not in self.terminals:
            raise CoclaError("hc_failed", "missing terminal")
        return dict(self.terminals[terminal])

    def send_wait(self, terminal, prompt, timeout):
        self.sent.append((terminal, prompt))
        self.terminals[terminal]["status"] = {"app": "claude-code", "state": "working"}
        if self.on_send:
            self.on_send(terminal, prompt, len(self.sent))
        self.terminals[terminal]["turn"] += 1
        self.terminals[terminal]["status"] = {"app": "claude-code", "state": "done"}
        return {"started": True, "wait": {"turn": self.terminals[terminal]["turn"]}}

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

    def tearDown(self):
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

    def test_delegate_returns_validated_result(self):
        self.fake.on_send = lambda terminal, prompt, count: self._write_result(prompt)
        response = self.service.delegate("reviewer", "review", "Review this")
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["summary"], "looks good")
        self.assertIn("do not modify", self.fake.sent[0][1])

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


if __name__ == "__main__":
    unittest.main()

