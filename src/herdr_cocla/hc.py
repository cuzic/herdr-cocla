from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .errors import CoclaError


class HcClient:
    def __init__(self, command: str = "hc"):
        self.command = command

    def _run(self, args: list[str], *, timeout: int = 30, capture: bool = True) -> Any:
        argv = [self.command, *args]
        try:
            completed = subprocess.run(
                argv,
                check=False,
                text=True,
                capture_output=capture,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise CoclaError("hc_not_found", f"hc executable not found: {self.command}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CoclaError("hc_timeout", f"hc command timed out: {' '.join(argv[:3])}") from exc
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "hc command failed").strip()
            try:
                parsed = json.loads(completed.stdout or completed.stderr)
                message = parsed.get("error", {}).get("message", message)
            except (json.JSONDecodeError, AttributeError):
                pass
            raise CoclaError(
                "hc_failed",
                message,
                details={"returncode": completed.returncode, "argv": argv[1:]},
            )
        if not capture:
            return None
        output = completed.stdout.strip()
        if not output:
            return {}
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise CoclaError("hc_invalid_json", "hc returned non-JSON output") from exc

    def version(self) -> str:
        try:
            completed = subprocess.run(
                [self.command, "--version"], check=False, text=True, capture_output=True, timeout=10
            )
        except FileNotFoundError as exc:
            raise CoclaError("hc_not_found", f"hc executable not found: {self.command}") from exc
        if completed.returncode != 0:
            raise CoclaError("hc_failed", completed.stderr.strip() or "hc --version failed")
        return completed.stdout.strip()

    def start(self, name: str, cwd: Path, claude_command: str) -> dict:
        return self._run(
            ["run", "--json", "--bg", "--name", name, "--cwd", str(cwd), claude_command],
            timeout=45,
        )

    def get(self, terminal: str) -> dict:
        return self._run(["get", "--json", terminal])

    def send_wait(self, terminal: str, prompt: str, timeout: int) -> dict:
        return self._run(
            [
                "send",
                "--json",
                "--wait",
                "--timeout",
                str(timeout),
                terminal,
                prompt,
            ],
            timeout=timeout + 20,
        )

    def attach(self, terminal: str) -> None:
        self._run(["attach", terminal], capture=False, timeout=7 * 24 * 3600)

    def interrupt(self, terminal: str) -> dict:
        return self._run(["interrupt", "--json", terminal], timeout=20)

    def server_status(self) -> dict:
        return self._run(["server", "status", "--json"])


