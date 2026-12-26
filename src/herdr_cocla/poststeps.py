"""Verify, commit and push after an implement job, run by the client's herdr-cocla.

The worker never touches Git (ADR-0007). Once its result has passed herdr-cocla's Git check,
the submit or wait process that received the result runs the client's verify commands in the
worktree root, then commits and pushes with fixed steps (ADR-0008). They run here, with the
client's own privileges and environment, never in the broker: a queue file must not be able
to make the host run commands.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from . import gitguard
from .errors import CoclaError

OUTPUT_TAIL_LINES = 40


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_verify(cwd: Path, command: str, timeout: int) -> dict:
    """Run one verify command through the shell (sh -c; cmd on Windows), stdout and stderr together."""
    started = time.monotonic()
    process = subprocess.Popen(
        command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(process)
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            # A process that left the group (setsid) still holds the pipe: stop reading it.
            process.stdout.close()
            process.wait()
            output = b""
    except BaseException:
        # Interrupted: stop the whole command, then let the interrupt through (nothing commits).
        _kill_tree(process)
        raise
    lines = output.decode("utf-8", errors="replace").splitlines()
    entry = {
        "cmd": command,
        "exit_code": None if timed_out else process.returncode,
        "duration_s": round(time.monotonic() - started, 3),
        "output_tail": "\n".join(lines[-OUTPUT_TAIL_LINES:]),
    }
    if timed_out:
        entry["timed_out"] = True
    return entry


def _push(cwd: Path, branch: str) -> dict:
    name = branch.removeprefix("refs/heads/")
    remote = gitguard._optional(cwd, "config", f"branch.{name}.remote")
    merge = gitguard._optional(cwd, "config", f"branch.{name}.merge")
    if (remote or "").startswith("-") or (merge or "").startswith("-"):
        return {"ok": False, "remote_ref": None, "error": f"refusing an upstream that looks like an option: {remote} {merge}"}
    if remote and merge:
        args = ["push", remote, f"HEAD:{merge}"]
        remote_ref = f"{remote}/{merge.removeprefix('refs/heads/')}"
    else:
        args = ["push", "-u", "origin", name]
        remote_ref = f"origin/{name}"
    completed = gitguard._git(cwd, *args, check=False, timeout=600)
    if completed.returncode != 0:
        return {"ok": False, "remote_ref": remote_ref, "error": completed.stderr.strip()[-2000:]}
    return {"ok": True, "remote_ref": remote_ref, "error": None}


def apply(
    reply: dict, cwd: Path, *, verify: list[str], message: str | None, push: bool, timeout: int,
) -> dict:
    """Add verify, commit and push outcomes to a queue reply; fail closed at every step."""
    try:
        return _apply(reply, cwd, verify=verify, message=message, push=push, timeout=timeout)
    except (CoclaError, OSError) as exc:
        # Still print the job's reply: the worker's changes stay in the worktree, uncommitted.
        detail = exc.message if isinstance(exc, CoclaError) else str(exc)
        return {**reply, "ok": False, "post_steps_error": detail}


def _apply(
    reply: dict, cwd: Path, *, verify: list[str], message: str | None, push: bool, timeout: int,
) -> dict:
    result = reply.get("result") if isinstance(reply.get("result"), dict) else {}
    check = result.get("git_check")
    if not isinstance(check, dict):
        return {**reply, "ok": False, "post_steps_error": "post-job steps need an implement job result"}
    if not (reply.get("ok") is True and check.get("ok") is True):
        return {**reply, "post_steps_skipped": "job_failed"}
    reply = {**reply, "verify": []}
    for command in verify:
        entry = run_verify(cwd, command, timeout)
        reply["verify"].append(entry)
        if entry["exit_code"] != 0:
            return {**reply, "ok": False, "post_steps_error": f"verify failed: {command}"}
    if message is None:
        return reply
    # Commit only what the Git check saw: same HEAD, same content. Otherwise a verify command
    # (a formatter, a snapshot update) or someone else changed the worktree in between.
    head = gitguard._optional(cwd, "rev-parse", "--verify", "HEAD")
    if not check.get("worktree_tree"):
        return {**reply, "ok": False, "post_steps_error": "the Git check has no content record (older herdr-cocla); not committed"}
    if head != check.get("head_after") or gitguard.worktree_tree(cwd) != check["worktree_tree"]:
        return {**reply, "ok": False, "post_steps_error": "the worktree changed after the Git check; not committed"}
    if not check.get("files_changed"):
        return {**reply, "commit": {"no_changes": True, "sha": None, "files": []}}
    gitguard._git(cwd, "add", "-A", timeout=600)
    if gitguard._git(cwd, "write-tree").stdout.strip() != check["worktree_tree"]:
        gitguard._git(cwd, "reset", "-q")
        return {**reply, "ok": False, "post_steps_error": "the worktree changed while staging; not committed"}
    committed = gitguard._git(cwd, "commit", "-q", "-F", "-", check=False, input=message, timeout=600)
    if committed.returncode != 0:
        gitguard._git(cwd, "reset", "-q")  # leave the changes unstaged, as the worker left them
        return {**reply, "ok": False, "post_steps_error": "git commit failed: " + committed.stderr.strip()[-2000:]}
    sha = gitguard._git(cwd, "rev-parse", "HEAD").stdout.strip()
    files = gitguard._git(cwd, "show", "--name-only", "--format=", "-z", "HEAD").stdout.split("\0")
    reply["commit"] = {"sha": sha, "files": [name for name in files if name]}
    if push:
        branch = check.get("branch")
        if not branch:
            reply["push"] = {"ok": False, "remote_ref": None, "error": "detached HEAD; nothing to push to"}
        else:
            reply["push"] = _push(cwd, branch)
        if not reply["push"]["ok"]:
            reply["ok"] = False
            reply["post_steps_error"] = "push failed; the commit stays local"
    return reply
