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

Choosing the session directory for a review: the worker starts in REPO, and Claude
Code stops at "trust this folder" in a directory it has not trusted, so `delegate`
reports `not_ready`. Do not create a fresh clone (for example under /tmp) to review a
PR or branch.

1. Run `herdr-cocla status --json` first. If a queue for the same `repo` and target
   already has a live worker that is not blocked, submit with exactly that `repo` path
   so the existing worker and broker are reused.
2. Otherwise use the existing, already trusted checkout of the target repository as
   REPO (where you or the user normally work), not a new directory.
3. Do not switch that checkout to the PR branch. Ask the worker to read the change
   through Git or gh instead:

   ```sh
   git -C "$REPO" fetch origin pull/189/head   # make the PR commits available locally; no checkout
   herdr-cocla submit "$REPO" opus 'Review PR #189. Read it with `gh pr diff 189` or
   `git diff origin/main...FETCH_HEAD`, and `git show FETCH_HEAD:path/to/file` for full
   files. Do not check out branches or edit files.'
   ```

   Run the fetch yourself before submitting; a read-only worker should only read.
   `git show <commit>` and `git diff <base>...<head>` work the same way for local branches.
4. If no trusted checkout exists, stop and tell the user: the worker needs a directory
   they have trusted; they can run `herdr-cocla attach SESSION` and answer the trust
   prompt themselves, or name a checkout to use. Never answer the trust prompt, add
   bypass flags, or edit trust settings on their behalf.

Implement jobs (only when the user asks for implementation and the setting
`implement_enabled` is on): `herdr-cocla submit --mode implement WORKTREE TARGET 'TASK'`.
The worker may edit files in that clean, dedicated worktree and run builds and tests,
never Git. Check `result.git_check.ok`, review the diff yourself, then commit and push.
A `git_state_changed` error means the worker touched Git: inspect before doing anything.
With `--worktree NAME`, herdr-cocla creates (or reuses) `REPO/.worktrees/<repo>-NAME` on
branch NAME and its own worker, so pass the checkout as REPO.
To let herdr-cocla run the checks and commit, add `--verify 'CMD'` (repeatable; pass
formatters with `--check`), `--commit-message-file FILE` and, if the user allowed pushing,
`--push`. Read `verify`, `commit` and `push` in the reply.

Running several workers at once (when you lead a larger task):

1. Split the work into independent parts with disjoint files. Give each implement part
   its own `--worktree NAME`; one worktree takes one job at a time. Reviews and
   investigations can share the checkout, one queue per target.
2. Send each part without waiting, to different targets or worktrees:
   `herdr-cocla submit --no-wait --mode implement --worktree part-a REPO codex 'TASK'`
   `herdr-cocla submit --no-wait --mode implement --worktree part-b REPO opus 'TASK'`
   Each prints `{id, repo, target, wait}`. Keep them.
3. Collect each result by running its `wait` argv (add `--verify`, `--commit-message-file`
   and `--push` there; they cannot be given to `submit --no-wait`). Exit 3 means still
   pending (`state`: queued or running): run the same `wait` again later. Exit 4
   (`broker_dead`) means nobody will answer: run `herdr-cocla job recover JOB_ID` when a
   `job_id` is given, then decide whether to submit again.
4. Check every reply yourself (`ok`, `result.status`, `git_check`, `verify`), then merge
   or cherry-pick the branches into the user's branch only as the user allows. Ask
   another worker to review a part before you integrate it when the change is risky.
5. When a part is done, stop its worker: `herdr-cocla stop WORKTREE TARGET
   --remove-worktree` (keeps the branch; refuses a worktree with changes). Workers and
   brokers otherwise keep running, and `git worktree remove` alone does not stop them.

If you started a session yourself (`herdr-cocla session start NAME` then
`herdr-cocla delegate --session NAME --mode MODE --task '...'`), end it with
`herdr-cocla session stop NAME` once you are done with it, and before you remove its
directory. Workers otherwise stay alive and idle; each holds resources (inotify instances)
until stopped. If `session stop` says the session is working or a job may still finish,
wait for it, collect it (`herdr-cocla job recover JOB_ID`) or give it up
(`herdr-cocla job cancel JOB_ID`), then run `session stop` again. Prefer `submit` and
`stop` above, which handle this.

Use `--worktree` for every implement part rather than worktrees made elsewhere: those
stop at Codex's trust prompt (`not_sent` / `agent_status_unavailable`). Never send two
implement jobs to one worktree; the second fails with `worktree_busy`.

Example:

```sh
herdr-cocla submit "$PWD" codex 'Review the current diff for correctness and missing tests. Do not edit files.'
```
