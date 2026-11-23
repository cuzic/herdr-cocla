---
name: herdr-cocla
description: Delegate bounded read-only consultation, review, or investigation to an ordinary interactive Claude Code session managed by current herdr-core/hc.
---

# Herdr CoCla

Use the `herdr-cocla` CLI as the only lifecycle interface. Do not call `claude -p`, a
Claude SDK/provider API, extracted OAuth tokens, or ad-hoc terminal scraping.

1. Run `herdr-cocla doctor --json` before first use and report routing warnings.
2. Reuse a named session when its status is ready and its lifecycle budget permits it;
   otherwise run `herdr-cocla session start NAME --cwd PATH`.
3. Delegate only bounded read-only tasks with `consult`, `review`, or `investigate`.
4. Consume the validated `result` returned by `delegate`; never parse `hc read` as the
   answer channel.
5. If a job was interrupted, run `herdr-cocla job recover JOB_ID`. Never resubmit an
   `interrupted_unknown` job automatically.
6. If the terminal is blocked on permission, tell the user to attach. Never type an
   approval or add permission-bypass flags.

Example:

```sh
herdr-cocla delegate --session reviewer --mode review --task "Review the current diff"
```
