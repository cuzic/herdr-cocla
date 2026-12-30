"""Interactive coding agents that herdr-cocla can start as workers."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import CoclaError


@dataclass(frozen=True)
class AgentSpec:
    name: str
    display: str
    # The application name Herdr reports in terminal status and foreground metadata.
    hc_app: str
    # Config key naming the executable.
    command_key: str
    # Config key with extra arguments for worker sessions, if any.
    worker_args_key: str | None
    # Flag that grants the worker write access to an extra directory (for result.json).
    writable_dir_flag: str | None = None
    # Whether herdr-cocla installs Claude Code observation hooks.
    observable: bool = False
    # Arguments that skip the agent's first-run workspace-trust prompt for this run only.
    # Without them a worker started in a new worktree waits at that prompt, reports no
    # semantic status, and every delegation fails closed with agent_status_unavailable.
    trust_args: tuple[str, ...] = ()
    # Whether an implement job's result goes inside the worktree. Muse Code's sandbox cannot
    # write the private jobs directory and has no flag for an extra writable root, so it
    # would stop at an approval prompt after every job; herdr-cocla moves the file out.
    result_in_workspace: bool = False
    # Arguments that keep startup dialogs that need no decision (an update notice) off a worker;
    # skipped when the worker args already name the same key.
    quiet_args: tuple[str, ...] = ()
    # Whether the worker's directories are trusted for this run by a config override (Codex has
    # no trust flag); unlike Muse's --trust-workspace it needs the directories, so the service adds it.
    trust_by_config: bool = False


AGENTS: dict[str, AgentSpec] = {
    "claude": AgentSpec(
        "claude", "Claude Code", "claude-code", "claude_command", None, observable=True,
    ),
    "codex": AgentSpec(
        "codex", "Codex", "codex", "codex_command", "codex_worker_args", writable_dir_flag="--add-dir",
        quiet_args=("-c", "check_for_update_on_startup=false"), trust_by_config=True,
    ),
    "muse": AgentSpec(
        "muse", "Muse Code", "muse", "muse_command", "muse_worker_args", trust_args=("--trust-workspace",),
        result_in_workspace=True,
    ),
}

# Review targets: Claude model aliases keep their historical queue and session names.
CLAUDE_TARGETS = {"opus": "opus", "sonnet": "sonnet"}
TARGETS = ("opus", "sonnet", "claude", "codex", "muse")


def agent(name: str) -> AgentSpec:
    try:
        return AGENTS[name]
    except KeyError as exc:
        raise CoclaError("invalid_agent", f"agent must be one of: {', '.join(sorted(AGENTS))}") from exc


def parse_target(target: str) -> tuple[AgentSpec, str | None]:
    """Map a review target to its worker agent and default model."""
    if target in CLAUDE_TARGETS:
        return AGENTS["claude"], CLAUDE_TARGETS[target]
    if target in AGENTS:
        return AGENTS[target], None
    raise CoclaError("invalid_target", f"target must be one of: {', '.join(TARGETS)}")


def validate_model(model: str) -> str:
    if not model or model.startswith("-") or any(char.isspace() for char in model) or "\0" in model:
        raise CoclaError("invalid_model", "model must be a model alias or ID without spaces")
    return model
