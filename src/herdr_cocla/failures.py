"""Why a job failed, and whether another worker could do it (ADR-0012).

herdr-cocla only classifies; a client decides whether to retry or hand the task to another
agent. retryable means "another attempt, possibly by another worker, may succeed"; it is false
when the task or its worktree needs a person first.
"""

from __future__ import annotations

# Error codes from delegate, the broker and wait, by cause.
CODES = {
    "trust_prompt": {"agent_status_unavailable"},
    "busy": {"not_ready", "session_busy", "broker_busy", "broker_stopping", "capacity"},
    "timeout": {"job_timeout", "protocol_incomplete", "hc_timeout", "interrupted_unknown"},
    "broker_dead": {"broker_dead"},
    "worktree": {"worktree_busy", "worktree_dirty", "not_worktree_root", "git_operation_in_progress"},
    "git_violation": {"git_state_changed"},
    "policy": {"policy_violation"},
    "verify": {"verify_failed"},
    "config": {"implement_disabled", "invalid_task", "invalid_mode", "agent_mismatch", "session_cwd_mismatch",
               "invalid_request_fields", "invalid_request", "continue_mismatch"},
}
NOT_RETRYABLE = {"worktree", "config", "needs_input", "cancelled"}
RATE_LIMIT_REASONS = {"rate_limit", "billing_error", "account_on_hold"}


def classify(code: str | None = None, result: dict | None = None, stop_failure: str | None = None) -> dict:
    """{cause, retryable} for an error code, a worker result, or Claude Code's last StopFailure reason."""
    status = (result or {}).get("status")
    error = (result or {}).get("error") or {}
    code = code or (error.get("code") if isinstance(error, dict) else None)
    if stop_failure in RATE_LIMIT_REASONS:
        cause = "rate_limit"
    elif status in {"needs_input", "cancelled"}:
        cause = status
    elif status == "blocked":
        cause = "sandbox"
    else:
        cause = next((name for name, codes in CODES.items() if code in codes), None)
        cause = cause or ("worker_failed" if status == "failed" else "error")
    return {"cause": cause, "retryable": cause not in NOT_RETRYABLE}
