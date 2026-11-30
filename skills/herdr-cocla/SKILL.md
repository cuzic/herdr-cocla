---
name: herdr-cocla
description: Delegate bounded read-only consultation, review, or investigation, or (when enabled) worktree-only implementation, to another ordinary interactive coding agent (Claude Code, Codex, or Muse Code) managed by current herdr-core/hc.
---

# Herdr CoCla

Use the `herdr-cocla` CLI as the only lifecycle interface. Do not call `claude -p`,
`codex exec`, `muse exec`, a provider SDK/API, extracted OAuth tokens, or ad-hoc
terminal scraping.

Workers (who answers) are chosen by target: `opus` or `sonnet` (Claude Code with that
model), `claude`, `codex`, or `muse`. Pick a worker that is a different agent from
yourself unless the user asks otherwise.

1. Run `herdr-cocla doctor --json` before first use and report routing warnings.
2. Publish the request and wait for its JSON result:
   `herdr-cocla submit "$PWD" TARGET 'Review ... without editing files.'`
   `submit` starts the worker and its broker when none is running.
   If waiting stops early, use `herdr-cocla wait "$PWD" TARGET REQUEST_ID`.
3. If the result stays pending after `submit` started a worker, the worker may be
   waiting on a first-run dialog. Tell the user to run the `herdr-cocla attach SESSION`
   command that `submit` printed.
4. Delegate only bounded tasks, read-only unless it is an implement job (below). Consume the validated `result`; never parse
   `hc read` as the answer channel.
5. If a job was interrupted, run `herdr-cocla job recover JOB_ID`. Never resubmit an
   `interrupted_unknown` job automatically.
6. If your sandbox blocks `herdr-cocla submit` from writing the review queue, request
   the normal approval to run it outside the sandbox. Never use bypass flags.
7. If a worker terminal is blocked on permission, a trust dialog, or first-time setup,
   tell the user to attach. Never type an approval or add permission-bypass flags.

Implement jobs (only when the user asks for implementation and the setting
`implement_enabled` is on): `herdr-cocla submit --mode implement WORKTREE TARGET 'TASK'`.
The worker may edit files in that clean, dedicated worktree and run builds and tests,
never Git. Check `result.git_check.ok`, review the diff yourself, then commit and push.
A `git_state_changed` error means the worker touched Git: inspect before doing anything.

Example:

```sh
herdr-cocla submit "$PWD" codex 'Review the current diff for correctness and missing tests. Do not edit files.'
```
