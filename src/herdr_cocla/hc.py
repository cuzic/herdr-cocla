from __future__ import annotations

import json
import os
import socket
import time
import re
import subprocess
from pathlib import Path
from typing import Any, Sequence

from .errors import CoclaError

TERMINAL_RE = re.compile(r"^t[a-z0-9]+$")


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
            error = self._read_error(completed.stdout) or self._read_error(completed.stderr)
            details = {"returncode": completed.returncode, "argv": argv[1:]}
            if error:
                message = error["message"]
                if error.get("kind"):
                    details["hc_kind"] = error["kind"]
                if error.get("hint"):
                    details["hc_hint"] = error["hint"]
            lowered = message.lower()
            if any(context in lowered for context in ("cannot start core", "cannot connect to core", "socket")) and any(
                reason in lowered for reason in ("read-only file system", "operation not permitted", "permission denied")
            ):
                message += (
                    ". herdr-core needs writable state and runtime directories and access to its local socket. "
                    "If this command is sandboxed, retry from a regular local terminal on the herdr-core host. "
                    "Starting the core there still requires socket access from any client that uses it."
                )
            raise CoclaError(
                "hc_failed",
                message,
                details=details,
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

    @staticmethod
    def _read_error(output: str | None) -> dict | None:
        if not output:
            return None
        for candidate in [output, *reversed(output.splitlines())]:
            try:
                payload = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"]:
                return error
        return None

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

    def start(
        self, name: str, cwd: Path, claude_command: str | Sequence[str], *, model: str | None = None,
        session_id: str | None = None, settings: Path | None = None, extra_args: Sequence[str] = (),
    ) -> dict:
        """Start an ordinary interactive agent (Claude Code, Codex, or Muse Code) in a named terminal."""
        # Shared worker sessions must outlive whichever agent or shell started them.
        args = ["run", "--json", "--bg", "--no-notify", "--no-parent", "--name", name, "--cwd", str(cwd)]
        command = [claude_command] if isinstance(claude_command, str) else list(claude_command)
        if model is not None:
            if not model or model.startswith("-") or any(char.isspace() for char in model) or "\0" in model:
                raise CoclaError("invalid_model", "model must be a model alias or ID")
            command.extend(["--model", model])
        if session_id is not None:
            command.extend(["--session-id", session_id])
        if settings is not None:
            command.extend(["--settings", str(settings)])
        command.extend(extra_args)
        args.extend(["--", *command] if len(command) > 1 else command)
        return self._run(args, timeout=45)

    def get(self, terminal: str, *, timeout: int = 30) -> dict:
        return self._run(["get", "--json", terminal], timeout=timeout)

    def read(self, terminal: str) -> dict:
        """The terminal's screen: {"text": ...}."""
        return self._run(["read", "--json", terminal], timeout=10)

    @staticmethod
    def observe_terminals(*, timeout: float = 2) -> list[dict]:
        """Query the existing local core without invoking hc's startup path."""
        endpoint = os.environ.get("HC_SOCKET")
        if not endpoint:
            runtime = os.environ.get("HC_RUNTIME") or os.environ.get("XDG_RUNTIME_DIR")
            scope = os.environ.get("HC_SESSION") or "default"
            if not runtime or not re.fullmatch(r"[a-zA-Z0-9_-]+", scope):
                raise CoclaError("hc_socket_unknown", "set HC_SOCKET to the existing Herdr core socket")
            endpoint = str(Path(runtime) / "herdr-core" / f"{scope}.sock")
        deadline = time.monotonic() + timeout
        request = b'{"jsonrpc":"2.0","id":1,"method":"terminal.list","params":{"all":true}}\n'
        data = bytearray()
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(timeout)
                connection.connect(endpoint)
                connection.sendall(request)
                while b"\n" not in data and len(data) < 16_000_000:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Herdr read timed out")
                    connection.settimeout(remaining)
                    chunk = connection.recv(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
            reply = json.loads(data.partition(b"\n")[0])
            result = reply.get("result") if isinstance(reply, dict) and reply.get("id") == 1 else None
            terminals = result.get("terminals") if isinstance(result, dict) else None
            if isinstance(terminals, list) and all(isinstance(item, dict) for item in terminals):
                return terminals
        except OSError as exc:
            raise CoclaError("hc_unavailable", f"could not read the existing Herdr core: {exc}") from exc
        except (ValueError, RecursionError):
            pass
        raise CoclaError("hc_invalid_response", "Herdr returned no valid terminal snapshot")

    def labeled_terminals(self, label: str) -> list[dict]:
        reply = self._run(["ls", "--json", "--label", label])
        terminals = reply.get("terminals") if isinstance(reply, dict) else reply
        if not isinstance(terminals, list) or any(not isinstance(item, dict) for item in terminals):
            raise CoclaError("hc_invalid_response", "hc ls did not return a terminal list")
        return terminals

    def label(self, terminal: str, label: str) -> None:
        self._run(["label", "--json", terminal, label])

    def run_background(self, cwd: Path, command: list[str], *, label: str | None = None) -> str:
        args = ["run", "--json", "--bg", "--no-parent", "--cwd", str(cwd)]
        if label is not None:
            args.extend(["--label", label])
        reply = self._run([*args, "--", *command], timeout=45)
        terminal = reply.get("address") or reply.get("terminal")
        if not isinstance(terminal, str) or not terminal:
            raise CoclaError("hc_invalid_response", "hc run did not return a terminal address")
        return terminal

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

    def send(self, terminal: str, message: str) -> dict:
        return self._run(["send", "--json", terminal, message], timeout=5)

    def keys(self, terminal: str, *keys: str) -> dict:
        return self._run(["keys", terminal, *keys], timeout=5)

    def attach(self, terminal: str) -> None:
        self._run(["attach", terminal], capture=False, timeout=7 * 24 * 3600)

    def kill(self, terminal: str) -> None:
        self._run(["kill", terminal], timeout=20)

    def interrupt(self, terminal: str) -> dict:
        return self._run(["interrupt", "--json", terminal], timeout=20)

    def server_status(self) -> dict:
        return self._run(["server", "status", "--json"])


