from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .config import Config, config_path, state_dir
from .errors import CoclaError
from .service import CoclaService, MODES, doctor


def _parser() -> argparse.ArgumentParser:
    def json_option(target: argparse.ArgumentParser) -> argparse.ArgumentParser:
        target.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="print machine-readable JSON",
        )
        return target

    parser = argparse.ArgumentParser(prog="herdr-cocla")
    json_option(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    json_option(sub.add_parser("doctor"))

    session = json_option(sub.add_parser("session"))
    session_sub = session.add_subparsers(dest="session_command", required=True)
    start = json_option(session_sub.add_parser("start"))
    start.add_argument("name")
    start.add_argument("--cwd", type=Path, default=Path.cwd())
    json_option(session_sub.add_parser("list"))
    show = json_option(session_sub.add_parser("show"))
    show.add_argument("name")

    attach = json_option(sub.add_parser("attach"))
    attach.add_argument("name")

    delegate = json_option(sub.add_parser("delegate"))
    delegate.add_argument("--session", required=True)
    delegate.add_argument("--mode", choices=sorted(MODES), required=True)
    delegate.add_argument("--task", required=True)
    delegate.add_argument("--wait-lock", type=float, default=0)
    delegate.add_argument("--callback-terminal")

    job = json_option(sub.add_parser("job"))
    job_sub = job.add_subparsers(dest="job_command", required=True)
    for name in ("get", "cancel"):
        command = json_option(job_sub.add_parser(name))
        command.add_argument("job_id")
    wait = json_option(job_sub.add_parser("wait"))
    wait.add_argument("job_id")
    wait.add_argument("--timeout", type=int, default=300)
    recover = json_option(job_sub.add_parser("recover"))
    recover.add_argument("job_id", nargs="?")

    config = json_option(sub.add_parser("config"))
    config_sub = config.add_subparsers(dest="config_command", required=True)
    json_option(config_sub.add_parser("show"))
    set_command = json_option(config_sub.add_parser("set"))
    set_command.add_argument("key")
    set_command.add_argument("value")

    json_option(sub.add_parser("cleanup"))
    return parser


def _print(value, as_json: bool) -> None:
    if as_json or isinstance(value, (dict, list)):
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        print(value)


def _set_config(config: Config, key: str, raw: str) -> dict:
    values = asdict(config)
    if key not in values:
        raise CoclaError("unknown_config_key", f"unknown config key: {key}")
    current = values[key]
    if isinstance(current, bool):
        if raw.lower() not in {"true", "false"}:
            raise CoclaError("invalid_config_value", "boolean value must be true or false")
        value = raw.lower() == "true"
    elif isinstance(current, int):
        try:
            value = int(raw)
        except ValueError as exc:
            raise CoclaError("invalid_config_value", "integer value required") from exc
    else:
        value = raw
    setattr(config, key, value)
    try:
        config.validate()
    except ValueError as exc:
        raise CoclaError("invalid_config_value", str(exc)) from exc
    config.save()
    return {"ok": True, "path": str(config_path()), "config": asdict(config)}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    try:
        try:
            config = Config.load()
        except (OSError, ValueError) as exc:
            raise CoclaError("invalid_config", str(exc)) from exc
        if args.command == "doctor":
            result = doctor(config)
        elif args.command == "config":
            result = (
                {"ok": True, "path": str(config_path()), "config": asdict(config)}
                if args.config_command == "show"
                else _set_config(config, args.key, args.value)
            )
        else:
            service = CoclaService(state_dir(), config)
            if args.command == "session":
                if args.session_command == "start":
                    result = {"ok": True, "session": service.start_session(args.name, args.cwd)}
                elif args.session_command == "list":
                    result = {"ok": True, "sessions": service.list_sessions()}
                else:
                    result = {"ok": True, "session": service.session_status(args.name)}
            elif args.command == "attach":
                service.attach(args.name)
                result = {"ok": True}
            elif args.command == "delegate":
                result = service.delegate(
                    args.session,
                    args.mode,
                    args.task,
                    wait_lock=args.wait_lock,
                    callback_terminal=args.callback_terminal,
                )
            elif args.command == "job":
                if args.job_command == "get":
                    result = service.get_job(args.job_id)
                elif args.job_command == "wait":
                    result = service.wait_job(args.job_id, args.timeout)
                elif args.job_command == "recover":
                    result = service.recover_jobs(args.job_id)
                else:
                    result = service.cancel_job(args.job_id)
            else:
                result = service.cleanup()
        _print(result, args.json)
        return 0 if result.get("ok", True) else 1
    except CoclaError as exc:
        print(json.dumps(exc.envelope(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(json.dumps(CoclaError("interrupted", "interrupted by user").envelope()), file=sys.stderr)
        return 130

