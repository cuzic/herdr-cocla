from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .agents import AGENTS
from .errors import CoclaError
from .hc import HcClient, TERMINAL_RE
from .observation import read_observation
from .storage import process_instance, read_json


def _broker_target(terminal: dict) -> tuple[Path, str, str] | None:
    foreground = terminal.get("foreground") or {}
    for argv in (foreground.get("argv"), terminal.get("argv")):
        if not isinstance(argv, list) or "broker" not in argv:
            continue
        argv = argv[argv.index("broker") + 1:]
        try:
            directory, repo, session = (argv[argv.index(flag) + 1] for flag in (
                "--directory", "--repo", "--session",
            ))
        except (ValueError, IndexError):
            continue
        if all(isinstance(value, str) for value in (directory, repo, session)):
            if Path(directory).is_absolute() and Path(repo).is_absolute():
                return Path(directory).resolve(), str(Path(repo).resolve()), session
    return None


def _count(path: Path) -> int | None:
    try:
        return sum(entry.name.endswith(".json") and entry.is_file() for entry in path.iterdir())
    except OSError:
        return None


def project_status(root: Path, queues: list[Path]) -> dict:
    errors = []
    try:
        terminals = {
            item["address"]: item for item in HcClient.observe_terminals()
            if isinstance(item.get("address"), str) and TERMINAL_RE.fullmatch(item["address"])
        }
    except CoclaError as exc:
        errors.append({"source": "herdr", "reason": exc.code, "message": exc.message})
        terminals = {}
    try:
        sessions = read_json(root / "sessions.json", restrict_permissions=False).get("sessions", {})
        if not isinstance(sessions, dict):
            raise CoclaError("invalid_json", "invalid session registry")
    except (CoclaError, OSError, ValueError, RecursionError) as exc:
        if getattr(exc, "code", None) != "not_found":
            errors.append({"source": "registry", "reason": str(exc)})
        sessions = {}

    discovered: dict[Path, set[str]] = {}

    def add(path: Path, source: str) -> None:
        discovered.setdefault(path.expanduser().resolve(), set()).add(source)

    try:
        for entry in (Path.home() / "herdr-cocla-reviews").iterdir():
            if entry.is_dir() and any(entry.joinpath(name).exists() for name in (".broker.lock", "requests", "results")):
                add(entry, "default")
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors.append({"source": "default", "reason": str(exc)})

    if override := os.environ.get("HERDR_REVIEW_QUEUE"):
        add(Path(override), "environment")
    for path in queues:
        add(path, "explicit")

    brokers: dict[Path, list[tuple[str, str, str]]] = {}
    for address, terminal in terminals.items():
        if terminal.get("state") != "live":
            continue
        if target := _broker_target(terminal):
            path, repo, session = target
            add(path, "herdr")
            brokers.setdefault(path, []).append((address, repo, session))

    rows = []
    for path, sources in sorted(discovered.items()):
        candidates = brokers.get(path, [])
        row = {"queue": str(path), "queue_sources": sorted(sources)}
        try:
            binding = read_json(path / ".broker-binding.json", max_bytes=4096, restrict_permissions=False)
        except (CoclaError, OSError, ValueError, RecursionError) as exc:
            if getattr(exc, "code", None) != "not_found":
                errors.append({"source": str(path), "reason": str(exc)})
            binding = {}

        broker_terminal = None
        state = "unknown"
        repo = binding.get("repo")
        session = binding.get("session")
        published = binding.get("state")
        if len(candidates) == 1:
            address, observed_repo, observed_session = candidates[0]
            if binding and ((repo, session) != (observed_repo, observed_session) or (
                binding.get("schema") == 2 and str(path) != binding.get("queue")
            )):
                state = "binding_mismatch"
            else:
                broker_terminal = address
                repo, session = observed_repo, observed_session
                terminal = terminals[address]
                pids = (terminal.get("pid"), (terminal.get("foreground") or {}).get("pid"))
                pid = binding.get("pid")
                if binding.get("schema") == 2 and isinstance(pid, int) and pid in pids:
                    state = published if published in {"starting", "ready", "draining"} else "unknown"
                    instance = binding.get("instance")
                    if isinstance(instance, str) and (path / f".broker-stop-{instance}.json").is_file():
                        state = "draining"
                elif not binding or binding.get("schema") is None:
                    state = "legacy"
        elif candidates:
            state = "ambiguous"
        elif published == "stopped":
            state = "stopped"
        elif binding.get("schema") == 2 and binding.get("queue") == str(path):
            pid, identity = binding.get("pid"), binding.get("process_instance")
            if (type(pid) is int and pid > 0 and isinstance(identity, str) and
                    process_instance(pid) == identity and published in {"starting", "ready", "draining"}):
                state = published

        record = sessions.get(session, {}) if isinstance(session, str) else {}
        claude = record.get("terminal") if isinstance(record, dict) and record.get("cwd") == repo else None
        claude_data = terminals.get(claude, {}) if isinstance(claude, str) else {}
        semantic = claude_data.get("status")
        codex = []
        clients = []
        if isinstance(repo, str):
            key = hashlib.sha256(os.fsencode(repo)).hexdigest()
            for address, item in sorted(terminals.items()):
                labels = item.get("labels") or {}
                if item.get("state") != "live" or item.get("cwd") != repo:
                    continue
                for client in AGENTS:
                    if labels.get(f"herdr-cocla-{client}") == key:
                        clients.append({"agent": client, "terminal": address})
                        if client == "codex":
                            codex.append(address)
        row.update({
            "repo": repo, "repo_exists": isinstance(repo, str) and Path(repo).is_dir(), "broker_state": state, "broker_terminal": broker_terminal,
            "claude_session": session, "claude_terminal": claude,
            "claude_state": claude_data.get("state"),
            "claude_observation": read_observation(root, record) if claude else {"state": "unavailable"},
            "claude_status": semantic.get("state") if isinstance(semantic, dict) else semantic,
            "worker_agent": record.get("agent", "claude") if isinstance(record, dict) and record else None,
            "codex_terminals": codex, "client_terminals": clients, "pending": _count(path / "requests"),
            "inflight": _count(path / "inflight"),
        })
        rows.append(row)
    unlinked = [
        {"name": name, "agent": record.get("agent", "claude"), "repo": record.get("cwd"), "terminal": record.get("terminal")}
        for name, record in sorted(sessions.items())
        if isinstance(record, dict) and not any(
            row["claude_session"] == name and row["repo"] == record.get("cwd") for row in rows
        )
    ]
    partial = bool(errors) or any(
        row["broker_state"] in {"unknown", "ambiguous", "binding_mismatch"}
        or row["pending"] is None or row["inflight"] is None for row in rows
    )
    return {"ok": not partial, "partial": partial, "queues": rows, "unlinked_claude_sessions": unlinked, "errors": errors}


def format_status(result: dict) -> str:
    lines = []
    for row in result["queues"]:
        clients = ",".join(f'{item["agent"]}:{item["terminal"]}' for item in row.get("client_terminals", [])) or "?"
        worker = row.get("worker_agent") or "claude"
        observation = ""
        if worker == "claude":
            observation = f'observation={row["claude_observation"].get("last_event", {}).get("event", row["claude_observation"]["state"])}  '
        lines.append(
            f'{row["queue"]}  {row["repo"] or "?"}{" (missing)" if row["repo"] and not row["repo_exists"] else ""}  '
            f'broker={row["broker_state"]}/{row["broker_terminal"] or "?"}  '
            f'{worker}={row["claude_session"] or "?"}/{row["claude_status"] or row["claude_state"] or "?"}  '
            f'{observation}client={clients}  pending={row["pending"]}  inflight={row["inflight"]}'
        )
    for session in result["unlinked_claude_sessions"]:
        lines.append(f'{session.get("agent", "claude")} {session["name"]}  {session["repo"]}  terminal={session["terminal"]}  queue=?')
    for error in result["errors"]:
        lines.append(f'{error["source"]}  {error.get("message", error["reason"])}')
    return "\n".join(lines) or "No review queues or Claude sessions found."
