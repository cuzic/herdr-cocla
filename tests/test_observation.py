import json
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from herdr_cocla.observation import input_observed, prepare_observation, read_observation
from herdr_cocla.storage import atomic_json, read_json


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.record, settings = prepare_observation(self.root, self.root)
        self.directory = settings.parent
        self.hooks = read_json(settings)["hooks"]

    def emit(self, name, **payload):
        command = self.hooks[name][0]["hooks"][0]["command"]
        result = subprocess.run(command, shell=True, capture_output=True, text=True, check=True, input=json.dumps({
            "session_id": self.record["session_id"], "cwd": str(self.root),
            "hook_event_name": name, **payload,
        }))
        self.assertEqual((result.stdout, result.stderr), ("", ""))

    def test_accepts_only_registered_session_and_exact_attempt(self):
        self.emit("SessionStart", session_id=str(uuid.uuid4()))
        self.assertFalse((self.directory / "SessionStart.json").exists())
        self.emit("SessionStart")
        job_id = str(uuid.uuid4())
        attempt = uuid.uuid4().hex
        kind = "RESULT REPAIR"
        atomic_json(self.root / "jobs" / job_id / "request.json", {
            "job_id": job_id, "claude_instance": self.record["instance"], "state": "running",
            "submission_attempt": {"id": attempt, "kind": kind},
        })
        header = f"HERDR-COCLA {kind}\nProtocol: 1\nJob ID: {job_id}\nAttempt ID: {attempt}\n"
        self.emit("UserPromptSubmit", prompt=f"Quoted example:\n{header}")
        self.assertFalse(list(self.directory.glob("UserPromptSubmit-*.json")))
        self.emit("UserPromptSubmit", prompt='\n\n<pasted_content id="b37d">\n<hc from="t2g">' + header + "private payload")
        self.emit("UserPromptSubmit", prompt='\n\n<pasted_content id="b37d">\n<hc from="t2g">' + header + "private payload")
        files = list(self.directory.glob("UserPromptSubmit-*.json"))
        self.assertEqual(len(files), 1)
        self.assertNotIn("private payload", files[0].read_text())
        observation = read_observation(self.root, {"observation": self.record})
        self.assertEqual(observation["last_event"]["attempt_id"], attempt)
        self.assertEqual(observation["last_event"]["attempt_kind"], kind)

    def test_capture_failure_is_silent_and_nonblocking(self):
        (self.directory / "config.json").write_text("{invalid")
        self.emit("SessionStart")
        self.assertEqual(read_observation(self.root, {"observation": self.record})["state"], "unavailable")

    def test_opted_in_status_line_preserves_display_and_filters_snapshot(self):
        from unittest.mock import patch

        with patch.dict("os.environ", {"HERDR_COCLA_STATUSLINE_COMMAND": "printf 'existing status'"}):
            record, settings = prepare_observation(self.root, self.root)
        config = read_json(settings)
        payload = {
            "session_id": record["session_id"], "model": {"display_name": "Opus"},
            "context_window": {"used_percentage": 12},
            "rate_limits": {"five_hour": {"used_percentage": 21, "resets_at": 42}},
            "private": "do not retain",
        }
        result = subprocess.run(config["statusLine"]["command"], shell=True, input=json.dumps(payload),
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "existing status")
        self.assertEqual(result.stderr, "")
        snapshot = read_json(settings.parent / "StatusLine.json")
        self.assertEqual(snapshot["model"], {"display_name": "Opus"})
        self.assertEqual(snapshot["rate_limits"]["five_hour"]["resets_at"], 42)
        self.assertNotIn("private", snapshot)

    def test_clear_moves_observation_to_the_new_session(self):
        self.emit("SessionStart")
        self.emit("SessionEnd", reason="clear")
        new_session = str(uuid.uuid4())
        self.emit("SessionStart", session_id=new_session, source="clear")
        self.emit("StopFailure", error="server_error")
        self.emit("Stop", session_id=new_session)
        observation = read_observation(self.root, {"observation": self.record})
        self.assertEqual(observation["state"], "observed")
        self.assertEqual(observation["session_id"], new_session)
        self.assertEqual(observation["last_event"]["event"], "Stop")
        self.assertFalse((self.directory / "StopFailure.json").exists())


    def test_input_evidence_survives_a_repair_attempt(self):
        job_id = str(uuid.uuid4())
        attempt = {"id": uuid.uuid4().hex, "kind": "DELEGATED JOB"}
        request = {"job_id": job_id, "claude_instance": self.record["instance"], "state": "running",
                   "submission_attempt": attempt}
        atomic_json(self.root / "jobs" / job_id / "request.json", request)
        header = f"HERDR-COCLA DELEGATED JOB\nProtocol: 1\nJob ID: {job_id}\nAttempt ID: {attempt['id']}\n"
        attempt["send_returned_at"] = "after send"
        request["prior_submission_attempts"] = [attempt]
        request["submission_attempt"] = {"id": uuid.uuid4().hex, "kind": "RESULT REPAIR"}
        atomic_json(self.root / "jobs" / job_id / "request.json", request)
        self.emit("UserPromptSubmit", prompt=header)
        self.assertTrue(input_observed(self.root, request))
