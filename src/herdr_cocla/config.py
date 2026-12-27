from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path


def _platform_dir(kind: str) -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if not base:
            base = str(Path.home() / "AppData" / "Local")
        return Path(base) / "herdr-cocla" / kind
    variable = "XDG_STATE_HOME" if kind == "state" else "XDG_CONFIG_HOME"
    fallback = Path.home() / (".local/state" if kind == "state" else ".config")
    return Path(os.environ.get(variable, fallback)) / "herdr-cocla"


LIST_KEYS = ("codex_args", "codex_worker_args", "muse_worker_args")
WORKER_ARG_KEYS = ("codex_worker_args", "muse_worker_args")
BYPASS_FLAGS = {
    "--dangerously-bypass-approvals-and-sandbox", "--dangerously-skip-permissions", "--yolo",
    "--disable-approval", "--disable-sandbox",
}


@dataclass
class Config:
    retention_days: int = 7
    send_timeout_seconds: int = 300
    repair_invalid_result: bool = True
    max_result_bytes: int = 2_000_000
    max_session_jobs: int = 25
    max_session_age_hours: int = 24
    max_context_percent: int = 0
    hc_command: str = "hc"
    claude_command: str = "claude"
    codex_command: str = "codex"
    muse_command: str = "muse"
    # Default arguments for the Codex client started by launch.
    codex_args: list[str] = field(default_factory=list)
    # Extra arguments for delegated worker sessions.
    codex_worker_args: list[str] = field(default_factory=list)
    muse_worker_args: list[str] = field(default_factory=list)
    # Implement jobs let a worker edit its worktree (never Git); off unless enabled explicitly.
    implement_enabled: bool = False
    implement_timeout_seconds: int = 3600
    # After the worker's turn ends without a result, how long it may stay idle before the
    # repair prompt (a backgrounded build or test starts a new turn when it finishes).
    implement_idle_grace_seconds: int = 1200
    # submit refuses to start another worker beyond this many live ones (0: no limit).
    max_live_workers: int = 8
    # Each --verify command that submit or wait runs after an implement job.
    verify_timeout_seconds: int = 3600

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or config_path()
        cfg = cls()
        if not path.exists():
            return cfg
        import tomllib

        with path.open("rb") as handle:
            raw = tomllib.load(handle)
        allowed = set(asdict(cfg))
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
        for key, value in raw.items():
            setattr(cfg, key, value)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        for key in LIST_KEYS:
            values = getattr(self, key)
            if not isinstance(values, list) or any(not isinstance(arg, str) or "\0" in arg for arg in values):
                raise ValueError(f"{key} must be an array of strings with no NUL characters")
            try:
                for arg in values:
                    arg.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(f"{key} must contain valid UTF-8 text") from exc
        for key in WORKER_ARG_KEYS:
            if any(arg.split("=", 1)[0] in BYPASS_FLAGS for arg in getattr(self, key)):
                raise ValueError(f"{key} must not bypass approvals or the sandbox")
        if not 1 <= self.retention_days <= 3650:
            raise ValueError("retention_days must be between 1 and 3650")
        if not 10 <= self.send_timeout_seconds <= 3600:
            raise ValueError("send_timeout_seconds must be between 10 and 3600")
        if not isinstance(self.implement_enabled, bool):
            raise ValueError("implement_enabled must be true or false")
        if not 60 <= self.implement_timeout_seconds <= 86_400:
            raise ValueError("implement_timeout_seconds must be between 60 and 86400")
        if not 0 <= self.implement_idle_grace_seconds <= 86_400:
            raise ValueError("implement_idle_grace_seconds must be between 0 and 86400")
        if not 0 <= self.max_live_workers <= 1000:
            raise ValueError("max_live_workers must be between 0 and 1000")
        if not 1 <= self.verify_timeout_seconds <= 86_400:
            raise ValueError("verify_timeout_seconds must be between 1 and 86400")
        if not 1024 <= self.max_result_bytes <= 100_000_000:
            raise ValueError("max_result_bytes must be between 1024 and 100000000")
        if not 1 <= self.max_session_jobs <= 10_000:
            raise ValueError("max_session_jobs must be between 1 and 10000")
        if not 1 <= self.max_session_age_hours <= 8760:
            raise ValueError("max_session_age_hours must be between 1 and 8760")
        if not 0 <= self.max_context_percent <= 100:
            raise ValueError("max_context_percent must be between 0 and 100")
        if self.max_context_percent != 0:
            raise ValueError("max_context_percent is not supported by current hc status; use 0")
        for name in ("hc_command", "claude_command", "codex_command", "muse_command"):
            value = getattr(self, name)
            if not value or any(character.isspace() for character in value):
                raise ValueError(f"{name} must be one executable path without arguments")
            lowered = value.lower()
            if name == "claude_command" and (
                lowered.endswith("-p") or "--print" in lowered or "dangerously-skip-permissions" in lowered
            ):
                raise ValueError("claude_command must name the ordinary interactive Claude executable")

    def save(self, path: Path | None = None) -> None:
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lines = []
        for key, value in asdict(self).items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, list):
                rendered = json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
            elif isinstance(value, str):
                rendered = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
            else:
                rendered = str(value)
            lines.append(f"{key} = {rendered}\n")
        temp = path.with_suffix(".tmp")
        temp.write_text("".join(lines), encoding="utf-8")
        if os.name != "nt":
            temp.chmod(0o600)
        temp.replace(path)


def state_dir() -> Path:
    override = os.environ.get("HERDR_COCLA_STATE_DIR")
    return Path(override).expanduser().resolve() if override else _platform_dir("state")


def config_path() -> Path:
    override = os.environ.get("HERDR_COCLA_CONFIG")
    return Path(override).expanduser().resolve() if override else _platform_dir("config") / "config.toml"

