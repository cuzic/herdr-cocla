from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .agents import AGENTS, TARGETS
from .config import Config, config_path, state_dir
from .errors import CoclaError
from .service import CoclaService, MODES, doctor


class _ArgumentParser(argparse.ArgumentParser):
    json_errors = False

    def error(self, message):
        if self.json_errors:
            print(json.dumps(CoclaError("invalid_arguments", message).envelope()))
            self.exit(2)
        super().error(message)


def _parser() -> argparse.ArgumentParser:
    def json_option(target: argparse.ArgumentParser) -> argparse.ArgumentParser:
        target.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="print machine-readable JSON",
        )
        return target

    parser = _ArgumentParser(prog="herdr-cocla")
    json_option(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    json_option(sub.add_parser("doctor"))

    session = json_option(sub.add_parser("session"))
    session_sub = session.add_subparsers(dest="session_command", required=True)
    start = json_option(session_sub.add_parser("start"))
    start.add_argument("name")
    start.add_argument("--cwd", type=Path, default=Path.cwd())
    start.add_argument("--model", help="model alias or ID for the new session")
    start.add_argument("--agent", choices=sorted(AGENTS), default="claude", help="interactive agent to start (default: claude)")
    json_option(session_sub.add_parser("list"))
    show = json_option(session_sub.add_parser("show"))
    show.add_argument("name")
    stop_session = json_option(session_sub.add_parser(
        "stop", help="end a session's worker and forget it (refused while it works)"))
    stop_session.add_argument("name")

    attach = json_option(sub.add_parser("attach"))
    attach.add_argument("name")

    delegate = json_option(sub.add_parser("delegate"))
    delegate.add_argument("--session", required=True)
    delegate.add_argument("--mode", choices=sorted(MODES), required=True)
    delegate.add_argument("--task", required=True)
    delegate.add_argument("--wait-lock", type=float, default=0)
    delegate.add_argument("--callback-terminal")
    delegate.add_argument("--job-id", help="reserve this UUID for job recovery")
    delegate.add_argument("--expect-cwd", type=Path, help="require this registered session directory")
    delegate.add_argument("--continue-from", metavar="JOB_ID", help="implement: build on that job's uncommitted changes")

    broker = sub.add_parser("broker", help="serve review requests from a shared directory")
    broker.add_argument("--directory", required=True, type=Path)
    broker.add_argument("--repo", required=True, type=Path)
    broker.add_argument("--session", required=True)
    broker.add_argument("--notify-terminal", help="send a short result notification to this local Herdr terminal")
    broker.add_argument("--ready-file", type=Path, help=argparse.SUPPRESS)

    status = json_option(sub.add_parser("status", help="inspect review queues and terminals"))
    status.add_argument("--queue", type=Path, action="append", default=[])

    restart = json_option(sub.add_parser("broker-restart", help="restart a verified review broker"))
    restart.add_argument("repo", nargs="?", default=".")
    restart.add_argument("model", nargs="?", choices=TARGETS, default="opus", metavar="TARGET")
    restart.add_argument("--directory", type=Path)
    restart.add_argument("--session")
    restart.add_argument("--timeout", type=float, default=60)
    restart.add_argument("--all", action="store_true",
                         help="restart every running broker under ~/herdr-cocla-reviews (REPO and TARGET are ignored)")

    launch = json_option(sub.add_parser(
        "launch",
        help="start the worker agent, the review broker, and Codex in Herdr",
        epilog="Pass -- followed by Codex arguments to replace the configured codex_args for this launch.",
    ))
    launch.add_argument("repo", nargs="?", default=".", help="target repository (default: current directory)")
    launch.add_argument(
        "model", nargs="?", choices=TARGETS, default="opus", metavar="TARGET",
        help="worker: opus, sonnet, claude, codex, or muse (default: opus)",
    )
    launch.add_argument("--worker-model", help="model for a newly started worker session")
    connection = launch.add_mutually_exclusive_group()
    connection.add_argument("--attach", "--attach-claude", "--attach-worker", action="store_true",
                            help="attach to the worker before starting Codex")
    connection.add_argument("--no-attach", action="store_true", help="prepare terminals without connecting")
    launch.add_argument("--adopt-codex", metavar="TERMINAL", help="reuse this existing local Codex terminal")
    launch.add_argument("--reuse-broker", action="store_true", help="use the broker already running for this review queue")
    serve = sub.add_parser("serve", help="prepare the worker and run the review broker in the foreground")
    serve.add_argument("repo")
    serve.add_argument("model", choices=TARGETS, metavar="TARGET")
    serve.add_argument("--worker-model", help="model for a newly started worker session")
    serve.add_argument("--attach", action="store_true", help="attach to the worker before starting the broker")
    submit = sub.add_parser(
        "submit", help="publish a review request and wait; starts the worker and broker when none is running",
    )
    submit.add_argument(
        "--mode", choices=("review", "implement"), default="review",
        help="implement: the worker may edit files in the repo worktree and run builds and tests, never Git;"
        " needs implement_enabled = true",
    )
    submit.add_argument("--no-wait", action="store_true",
                        help="print the request ID and exit; collect the result later with wait")
    submit.add_argument("--worktree", metavar="NAME",
                        help="implement in REPO/.worktrees/<repo>-NAME on branch NAME, created if missing")
    submit.add_argument("--base", metavar="REF", help="start a new --worktree branch at REF (default: REPO's HEAD)")
    submit.add_argument("--continue-from", metavar="JOB_ID",
                        help="implement: continue that job in its worktree, keeping its uncommitted changes")
    submit.add_argument("repo")
    submit.add_argument("model", choices=TARGETS, metavar="TARGET")
    submit.add_argument("task")
    review_wait = sub.add_parser("wait", help="wait for a shared-queue review result by request ID")
    review_wait.add_argument("repo")
    review_wait.add_argument("model", choices=TARGETS, metavar="TARGET")
    review_wait.add_argument("request_id")
    review_wait.add_argument("--timeout", type=int, help="seconds to wait (default: HERDR_REVIEW_WAIT_SECONDS)")
    cancel = sub.add_parser("cancel", help="withdraw a queued request, or cancel the job it became")
    cancel.add_argument("repo")
    cancel.add_argument("model", choices=TARGETS, metavar="TARGET")
    cancel.add_argument("request_id")
    jobs = json_option(sub.add_parser("jobs", help="list jobs, newest first"))
    jobs.add_argument("--state", help="only jobs in this state (running, finished, not_sent, ...)")
    jobs.add_argument("--limit", type=int, default=100)
    loop = sub.add_parser("loop", help="one pass over REPO/.loop/queue.json: start, check and finish tasks (ADR-0013)")
    loop.add_argument("repo", type=Path)
    loop_mode = loop.add_mutually_exclusive_group(required=True)
    loop_mode.add_argument("--once", action="store_true", help="run one pass and exit")
    loop_mode.add_argument("--check", action="store_true", help="validate the queue; submit nothing")
    stop = sub.add_parser("stop", help="stop a queue's broker and worker, and forget its session")
    stop.add_argument("repo")
    stop.add_argument("model", choices=TARGETS, metavar="TARGET")
    stop.add_argument("--remove-worktree", action="store_true", help="then git worktree remove REPO (never forced)")
    stop.add_argument("--timeout", type=float, default=60, help="seconds to wait for the current job (default 60)")
    for command in (submit, review_wait):
        steps = command.add_argument_group(
            "after an implement job", "run by this process once the job passed the Git check (ADR-0008)",
        )
        steps.add_argument("--verify", action="append", default=[], metavar="CMD",
                           help="run CMD in the worktree root; repeatable, stops at the first failure")
        message = steps.add_mutually_exclusive_group()
        message.add_argument("--commit-message", metavar="MSG", help="then git add -A and commit with MSG")
        message.add_argument("--commit-message-file", type=Path, metavar="PATH", help="commit message from PATH")
        steps.add_argument("--push", action="store_true", help="then push the branch to its upstream (no force)")
        steps.add_argument("--protect", action="append", default=[], metavar="PATTERN",
                           help="fail if the worker changed or deleted an existing file matching PATTERN (new files"
                           " are fine); ** spans directories; repeatable")
        steps.add_argument("--allowed-paths", action="append", default=[], metavar="PATTERN",
                           help="fail if the worker changed anything outside these patterns; repeatable")
        steps.add_argument("--keep-tests", action="store_true",
                           help="fail if a changed Rust file has fewer #[test] functions than before")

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


def _post_steps(args):
    """The verify, commit and push steps the command line asks for, as steps(reply, repo), or None."""
    message = args.commit_message
    if args.commit_message_file is not None:
        try:
            message = args.commit_message_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise CoclaError("invalid_commit_message", f"cannot read {args.commit_message_file}: {exc}") from exc
    if message is not None and not message.strip():
        raise CoclaError("invalid_commit_message", "commit message is empty")
    if args.push and message is None:
        raise CoclaError("invalid_post_steps", "--push needs --commit-message or --commit-message-file")
    if args.protect or args.allowed_paths:
        from .poststeps import pattern_regex

        for item in [*args.protect, *args.allowed_paths]:
            pattern_regex(item)  # reject a bad pattern before anything is queued
    if not args.verify and message is None and not (args.protect or args.allowed_paths or args.keep_tests):
        return None
    if getattr(args, "mode", "implement") != "implement":
        raise CoclaError("invalid_post_steps", "--verify, --commit-message and --push need --mode implement")
    try:
        timeout = Config.load().verify_timeout_seconds
    except (OSError, ValueError) as exc:
        raise CoclaError("invalid_config", str(exc)) from exc
    from .poststeps import apply

    return lambda reply, repo: apply(
        reply, repo, verify=args.verify, message=message, push=args.push, timeout=timeout,
        protect=args.protect, allowed=args.allowed_paths, keep_tests=args.keep_tests,
    )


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
    elif isinstance(current, list):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise CoclaError("invalid_config_value", f"{key} requires a JSON array of strings") from exc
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
    tokens = list(sys.argv[1:] if argv is None else argv)
    codex_args = None
    if next((token for token in tokens if token != "--json"), None) == "launch" and "--" in tokens:
        separator = tokens.index("--")
        codex_args = tokens[separator + 1:]
        tokens = tokens[:separator]
    command_index = next((index for index, token in enumerate(tokens) if token != "--json"), 0)
    if tokens[command_index:command_index + 2] == ["broker", "restart"]:
        tokens[command_index:command_index + 2] = ["broker-restart"]
    parser = _parser()
    command = tokens[command_index] if command_index < len(tokens) else None
    if "--json" in tokens and command in {"status", "broker-restart", "launch"}:
        parser.json_errors = True
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                action.choices[command].json_errors = True
    args = parser.parse_args(tokens)
    if args.command == "launch" and not args.no_attach:
        if getattr(args, "json", False):
            if "--json" not in tokens[:command_index]:
                parser.error("launch --json requires --no-attach")
            print("Warning: global --json on interactive launch is deprecated", file=sys.stderr)
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("launch needs a terminal; use launch --no-attach")
    if args.command == "broker-restart":
        if not math.isfinite(args.timeout) or args.timeout < 0:
            parser.error("--timeout must be a finite nonnegative number")
        if args.session and not args.directory:
            parser.error("--session requires --directory")
    if not hasattr(args, "json"):
        args.json = False
    try:
        if args.command == "status":
            from .status import format_status, project_status

            status = project_status(state_dir(), args.queue)
            _print(status if args.json else format_status(status), args.json)
            return 1 if status["partial"] else 0
        if args.command in {"submit", "wait"}:
            from .review import ReviewWorkflow

            steps = _post_steps(args)
            repo = Path(args.repo)
            if args.command == "submit":
                if args.no_wait and steps is not None:
                    raise CoclaError("invalid_post_steps", "with --no-wait, pass --verify, --commit-message and --push to wait")
                if (args.worktree or args.base) and (args.mode != "implement" or not args.worktree):
                    raise CoclaError("invalid_worktree", "--worktree needs --mode implement; --base needs --worktree")
            ReviewWorkflow(repo, args.model)  # validates the target before a worktree is made
            if args.command == "submit" and args.worktree:
                try:
                    enabled = Config.load().implement_enabled
                except (OSError, ValueError) as exc:
                    raise CoclaError("invalid_config", str(exc)) from exc
                if not enabled:
                    raise CoclaError(
                        "implement_disabled",
                        "implement jobs are off; enable them with: herdr-cocla config set implement_enabled true",
                    )
                from .gitguard import ensure_worktree, worktree_path
                from .service import NAME_RE

                session = f"{worktree_path(repo, args.worktree)[1].name}-{args.model}"
                if not NAME_RE.fullmatch(session):
                    raise CoclaError(
                        "invalid_worktree_name",
                        f"the worker session would be named {session}: lowercase, at most 32 characters; use a shorter NAME",
                    )
                repo = ensure_worktree(repo, args.worktree, args.base)
            workflow = ReviewWorkflow(repo, args.model)
            after = (lambda reply: steps(reply, workflow.broker.repo)) if steps else None
            if args.command == "submit":
                def load_config() -> Config:
                    try:
                        return Config.load()
                    except (OSError, ValueError) as exc:
                        raise CoclaError("invalid_config", str(exc)) from exc

                def service_factory() -> CoclaService:
                    return CoclaService(state_dir(), load_config())

                if args.mode == "implement" and not load_config().implement_enabled:
                    # The broker refuses too; failing here saves a round trip through the queue.
                    raise CoclaError(
                        "implement_disabled",
                        "implement jobs are off; enable them with: herdr-cocla config set implement_enabled true",
                    )
                if args.continue_from and args.mode != "implement":
                    raise CoclaError("invalid_post_steps", "--continue-from needs --mode implement")
                return workflow.submit(args.task, service_factory, mode=args.mode, after=after, wait=not args.no_wait,
                                       continue_from=args.continue_from)
            if args.timeout is not None and args.timeout < 0:
                raise CoclaError("invalid_timeout", "--timeout must be nonnegative")
            return workflow.wait(args.request_id, after, args.timeout)
        try:
            config = Config.load()
        except (OSError, ValueError) as exc:
            raise CoclaError("invalid_config", str(exc)) from exc
        if args.command == "doctor":
            result = doctor(config)
        elif args.command == "broker":
            from .broker import ReviewBroker

            from .hc import HcClient

            broker = ReviewBroker(
                args.directory, args.repo, args.session,
                notify_terminal=args.notify_terminal, hc=HcClient(config.hc_command),
            )
            broker.serve(ready_file=args.ready_file)
            if broker.upgraded:
                # Same terminal and arguments, new code; the lock was released when serve returned.
                print("Review broker restarting with the newly installed herdr-cocla", file=sys.stderr, flush=True)
                sys.stdout.flush()
                for attempt in range(10):
                    try:
                        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
                    except OSError:
                        time.sleep(3)  # the interpreter may be mid-reinstall
                raise CoclaError("broker_reexec_failed", "could not restart the broker with the new herdr-cocla")
            return 0
        elif args.command == "config":
            result = (
                {"ok": True, "path": str(config_path()), "config": asdict(config)}
                if args.config_command == "show"
                else _set_config(config, args.key, args.value)
            )
        else:
            service = CoclaService(state_dir(), config)
            if args.command == "broker-restart" and args.all:
                from .review import restart_all

                result = restart_all(service, timeout=args.timeout)
                _print(result, args.json)
                return 0 if result["ok"] else 1
            if args.command == "broker-restart":
                from .review import ReviewWorkflow

                workflow = ReviewWorkflow(Path(args.repo), args.model, directory=args.directory, session=args.session)
                result = workflow.restart(service, timeout=args.timeout)
                _print(result, args.json)
                return 3 if result.get("timed_out") else 0
            if args.command == "cancel":
                from .review import ReviewWorkflow

                result = ReviewWorkflow(Path(args.repo), args.model, require_repo=False).cancel(service, args.request_id)
                _print(result, True)
                return 0 if result.get("ok", True) else 1
            if args.command == "loop":
                from .loop import check, run_once

                if args.check:
                    result = check(args.repo)
                    _print(result, True)
                    return 0 if result["ok"] else 1
                _print(run_once(args.repo), True)
                return 0
            if args.command == "jobs":
                _print({"ok": True, "jobs": service.list_jobs(state=args.state, limit=args.limit)}, True)
                return 0
            if args.command == "stop":
                from .review import ReviewWorkflow

                if not math.isfinite(args.timeout) or args.timeout < 0:
                    raise CoclaError("invalid_timeout", "--timeout must be a finite nonnegative number")
                workflow = ReviewWorkflow(Path(args.repo), args.model, require_repo=False)
                result = workflow.stop(service, timeout=args.timeout, remove_worktree=args.remove_worktree)
                _print(result, True)
                return 3 if result.get("timed_out") else 0
            if args.command in {"launch", "serve"}:
                from .review import ReviewWorkflow

                workflow = ReviewWorkflow(Path(args.repo), args.model, worker_model=args.worker_model)
                if args.command == "launch":
                    result = workflow.launch(
                        service, attach=args.attach, reuse_broker=args.reuse_broker,
                        adopt_codex=args.adopt_codex, no_attach=args.no_attach,
                        codex_args=config.codex_args if codex_args is None else codex_args,
                        client_command=config.codex_command,
                    )
                    if args.json and args.no_attach:
                        _print(result, True)
                else:
                    workflow.prepare_session(service, attach=args.attach)
                    workflow.broker.serve()
                return 0
            elif args.command == "session":
                if args.session_command == "start":
                    result = {"ok": True, "session": service.start_session(
                        args.name, args.cwd, model=args.model, agent=args.agent,
                    )}
                elif args.session_command == "list":
                    result = {"ok": True, "sessions": service.list_sessions()}
                elif args.session_command == "stop":
                    result = service.stop_session(args.name)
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
                    job_id=args.job_id,
                    expected_cwd=args.expect_cwd,
                    continue_from=args.continue_from,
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
                from .review import cleanup_queues

                result = service.cleanup()
                result["queues_removed"] = cleanup_queues(service.config.retention_days)
        _print(result, args.json)
        return 0 if result.get("ok", True) else 1
    except (CoclaError, OSError) as exc:
        if isinstance(exc, OSError):
            if args.command not in {"broker-restart", "status", "launch", "stop"}:
                raise
            exc = CoclaError("operation_io_error", str(exc))
        noninteractive = args.command in {"broker-restart", "status"} or (
            args.command == "launch" and args.no_attach
        )
        destination = sys.stdout if noninteractive and args.json else sys.stderr
        print(json.dumps(exc.envelope(), ensure_ascii=False, indent=2), file=destination)
        if noninteractive and exc.code not in {
            "invalid_name", "invalid_repo", "invalid_codex_terminal", "codex_terminal_conflict",
            "session_cwd_mismatch", "broker_binding_mismatch", "broker_target_unverified",
        }:
            return 4
        return 2
    except KeyboardInterrupt:
        print(json.dumps(CoclaError("interrupted", "interrupted by user").envelope()), file=sys.stderr)
        return 130

