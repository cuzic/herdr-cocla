"""Independent Git checks around an implement job.

An implement worker may edit files in its worktree and run builds and tests, but must leave
Git alone: no commit, staging, branch switch, merge, rebase, or push. herdr-cocla records the
worktree before the job and verifies it afterwards instead of trusting the worker's report.

Refs under refs/heads are shared by every worktree of a repository, so only this worktree's
HEAD, its branch and that branch's upstream are compared; commits that other sessions make on
other branches are not violations.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .errors import CoclaError

# Muse Code's Linux sandbox creates directories such as .hg/ or .sl/ at the workspace root as
# mount targets and marks them with these files. Muse documents a directory holding only
# these markers as sandbox residue that is safe to delete; they outlive the sandbox when a
# sandboxed process (for example a backgrounded build) is still running.
SANDBOX_MARKER = ".tbh-sandbox-mountpoint."

RESULT_DIR_PATTERN = "/.herdr-cocla-*/"  # workers' answer directories (service.py)

# Files Git leaves in the worktree's git dir while an operation is in progress.
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG")


def _git(
    cwd: Path, *args: str, check: bool = True, timeout: int = 60, input: str | None = None,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
            stdin=subprocess.DEVNULL if input is None else None, input=input, timeout=timeout, check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CoclaError("git_failed", f"git {args[0]} failed: {exc}") from exc
    if check and completed.returncode != 0:
        raise CoclaError("git_failed", f"git {' '.join(args)} failed: {completed.stderr.strip()[:500]}")
    return completed


def _optional(cwd: Path, *args: str) -> str | None:
    completed = _git(cwd, *args, check=False)
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def changes(cwd: Path) -> list[dict]:
    """Uncommitted changes, including untracked files, from git status."""
    output = _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none").stdout
    entries = output.split("\0")
    result = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        item = {"path": entry[3:], "index": entry[0], "worktree": entry[1]}
        if entry[0] in "RC":
            # Renames and copies are followed by the original path.
            item["from"] = entries[index] if index < len(entries) else ""
            index += 1
        result.append(item)
    return result


def worktree_tree(cwd: Path) -> str:
    """The tree `git add -A` would commit now, built in a copy of the index so the real one is untouched.

    A copy keeps the index's file stamps and flags: only changed files are hashed, and the
    tree matches what the real `git add -A` stages.
    """
    with tempfile.TemporaryDirectory() as scratch:
        index = Path(scratch) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        real = cwd / _git(cwd, "rev-parse", "--git-path", "index").stdout.strip()
        if real.exists():
            shutil.copyfile(real, index)
        else:
            _git(cwd, "read-tree", "HEAD", env=env)
        _git(cwd, "add", "-A", env=env, timeout=600)
        return _git(cwd, "write-tree", env=env).stdout.strip()


def _try_worktree_tree(cwd: Path) -> str | None:
    # Only post-job commits need it, and they refuse to commit without it: never fail the job.
    try:
        return worktree_tree(cwd)
    except (CoclaError, OSError):
        return None


def remove_sandbox_residue(cwd: Path) -> list[str]:
    """Delete top-level untracked directories that hold nothing but sandbox mountpoint markers."""
    removed = []
    for entry in sorted(cwd.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or entry.name == ".git":
            continue
        children = list(entry.iterdir())
        if not children or not all(
            child.name.startswith(SANDBOX_MARKER) and child.is_file() and not child.is_symlink() for child in children
        ):
            continue
        if _git(cwd, "ls-files", "--", entry.name).stdout.strip():
            continue
        shutil.rmtree(entry)
        removed.append(entry.name)
    return removed


def exclude_result_dirs(cwd: Path) -> None:
    """Keep workers' answer directories (.herdr-cocla-<job>/) out of every Git check.

    One left by a job that timed out would otherwise make the worktree dirty or break a continuation.
    """
    exclude = cwd / _git(cwd, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if RESULT_DIR_PATTERN not in lines:
        try:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write(("\n" if lines and lines[-1] else "") + RESULT_DIR_PATTERN + "\n")
        except OSError as exc:
            raise CoclaError("git_failed", f"cannot write {exclude}: {exc}") from exc


def snapshot(cwd: Path, continue_from: dict | None = None) -> dict:
    """Record the worktree before an implement job; it must be a clean worktree root.

    continue_from (an earlier job's git_check) allows exactly that job's uncommitted changes.
    """
    cwd = cwd.resolve()
    top = Path(_git(cwd, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if top != cwd:
        raise CoclaError("not_worktree_root", f"implement jobs need the worktree root as session directory, got {cwd} in {top}")
    residue = remove_sandbox_residue(cwd)
    exclude_result_dirs(cwd)
    pending = changes(cwd)
    if pending and continue_from is not None:
        head = _git(cwd, "rev-parse", "--verify", "HEAD").stdout.strip()
        if head != continue_from.get("head_after") or worktree_tree(cwd) != continue_from.get("worktree_tree"):
            raise CoclaError(
                "continue_mismatch", "the worktree no longer holds exactly the changes of the job to continue",
                details={"changes": pending[:50]},
            )
        pending = []
    if pending:
        raise CoclaError(
            "worktree_dirty", "implement jobs need a clean worktree; commit or remove the changes first",
            details={"changes": pending[:50]},
        )
    in_progress = _in_progress(cwd)
    if in_progress:
        raise CoclaError("git_operation_in_progress", f"a Git operation is in progress: {', '.join(in_progress)}")
    head = _git(cwd, "rev-parse", "--verify", "HEAD").stdout.strip()
    upstream_ref = _optional(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    return {
        "head": head,
        "branch": _optional(cwd, "symbolic-ref", "-q", "HEAD"),
        "upstream_ref": upstream_ref,
        "upstream": _optional(cwd, "rev-parse", "--verify", "-q", "@{upstream}") if upstream_ref else None,
        "sandbox_residue_removed": residue,
    }


def _in_progress(cwd: Path) -> list[str]:
    found = []
    for name in IN_PROGRESS:
        path = _git(cwd, "rev-parse", "--git-path", name).stdout.strip()
        if (cwd / path).exists():
            found.append(name)
    return found


def verify(cwd: Path, before: dict) -> dict:
    """Compare the worktree with its snapshot. Returns the observed changes and any violations."""
    cwd = cwd.resolve()
    after = {
        "head": _optional(cwd, "rev-parse", "--verify", "HEAD"),
        "branch": _optional(cwd, "symbolic-ref", "-q", "HEAD"),
        "upstream": (
            _optional(cwd, "rev-parse", "--verify", "-q", before["upstream_ref"]) if before.get("upstream_ref") else None
        ),
    }
    residue = remove_sandbox_residue(cwd)
    observed = changes(cwd)
    violations = []
    if after["head"] != before["head"]:
        violations.append(f"HEAD moved from {before['head']} to {after['head']}")
    if after["branch"] != before["branch"]:
        violations.append(f"branch changed from {before['branch']} to {after['branch']}")
    warnings = []
    if before.get("upstream_ref") and after["upstream"] != before.get("upstream"):
        # Not a violation: any session's fetch moves the shared remote-tracking ref too.
        warnings.append(f"upstream {before['upstream_ref']} moved from {before['upstream']} to {after['upstream']}")
    staged = [item["path"] for item in observed if item["index"] not in {" ", "?"}]
    if staged:
        violations.append(f"changes were staged: {', '.join(staged[:20])}")
    for name in _in_progress(cwd):
        violations.append(f"a Git operation was left in progress: {name}")
    return {
        "ok": not violations,
        "head_before": before["head"],
        "head_after": after["head"],
        "branch": before["branch"],
        "violations": violations,
        "warnings": warnings,
        "sandbox_residue_removed": residue,
        "files_changed": sorted({item["path"] for item in observed}),
        "changes": observed,
        # Content as checked, so a later commit can prove it commits exactly this (ADR-0008).
        "worktree_tree": _try_worktree_tree(cwd) if not violations else None,
    }


WORKTREE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")


def main_checkout(repo: Path) -> Path:
    """The repository's main checkout, whichever of its worktrees REPO is in."""
    top = Path(_git(repo.expanduser(), "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    first = _git(top, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
    if "bare" in first[:3]:
        raise CoclaError("invalid_repo", "the repository has no main checkout (bare)")
    return Path(first[0].removeprefix("worktree ")).resolve()


def worktree_path(repo: Path, name: str) -> tuple[Path, Path]:
    """(main checkout, worktree path) for NAME; reads Git only."""
    if not WORKTREE_NAME.fullmatch(name):
        raise CoclaError("invalid_worktree_name", "worktree name: lowercase letters, digits, '_' and '-'")
    # Nested worktrees belong to the main checkout, not to another worktree.
    main = main_checkout(repo)
    return main, main / ".worktrees" / f"{main.name}-{name}"


def ensure_worktree(repo: Path, name: str, base: str | None = None) -> Path:
    """The worktree for branch NAME at <top>/.worktrees/<top name>-<NAME>, created if missing.

    Nested in the checkout so agents that trust a directory's children (Claude Code) need no
    new trust prompt; /.worktrees/ goes into info/exclude so the checkout stays clean. The
    directory name carries the repository name because session and queue names derive from it.
    """
    if base is not None and (not base or base.startswith("-")):
        raise CoclaError("invalid_base", "base must be a commit or branch name")
    main, path = worktree_path(repo, name)
    top = Path(_git(repo.expanduser(), "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    common = top / _git(top, "rev-parse", "--git-common-dir").stdout.strip()
    if path.exists():
        if Path(_git(path, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != path:
            raise CoclaError("worktree_conflict", f"{path} exists but is not a worktree root")
        if _optional(path, "symbolic-ref", "-q", "HEAD") != f"refs/heads/{name}":
            raise CoclaError("worktree_conflict", f"{path} is not on branch {name}")
        return path
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if "/.worktrees/" not in lines:
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write(("\n" if lines and lines[-1] else "") + "/.worktrees/\n")
    if _optional(main, "rev-parse", "--verify", "-q", f"refs/heads/{name}"):
        if base is not None:
            raise CoclaError("branch_exists", f"branch {name} exists; omit --base to use it")
        _git(main, "worktree", "add", str(path), name, timeout=600)
    else:
        start = base or _git(top, "rev-parse", "--verify", "HEAD").stdout.strip()
        _git(main, "worktree", "add", "-b", name, str(path), start, timeout=600)
    return path
