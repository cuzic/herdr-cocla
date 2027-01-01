# herdr-cocla

`herdr-cocla` lets Codex delegate a bounded task to an ordinary interactive
Claude Code session running in `herdr-core`. The same protocol also works between
other interactive agents: any of Claude Code, Codex, and Muse Code can ask another
(see [Other agent pairs](#other-agent-pairs)).

It deliberately does **not** use `claude -p`, Claude Agent SDK, the Anthropic
API, or extracted OAuth credentials. Authentication and billing remain inside
the official interactive `claude` process. Always verify the active account and
allowance with Claude Code's own `/status` and `/usage` screens.

> Alpha: the current release fails closed unless Claude Code reports a recognized
> semantic status through herdr-core. Resting `idle` and `done` states are accepted;
> `working`, `blocked`, missing, and unknown states are not sent to.

## Requirements

- Python 3.11+
- `herdr-core` / `hc`
- official Claude Code CLI, already signed in
- optional: Codex CLI and/or Muse Code (`muse`), already signed in, to use them as
  workers or clients
- macOS or Linux; Windows support is experimental

## Install from a checkout

```sh
python -m pip install -e .
herdr-cocla doctor
```

## Install the Codex Skill

The Python package does not place files in Codex's discovery directories. With a current
GitHub CLI that provides the preview `gh skill` command (`gh skill --help` verifies it),
install the repository's Skill with:

```sh
# From a local checkout, for the current project:
gh skill install "$PWD" herdr-cocla --from-local --agent codex --scope project

# From the published repository, for all projects owned by this user:
gh skill install OWNER/herdr-cocla herdr-cocla --agent codex --scope user
```

On an older GitHub CLI without `gh skill`, either upgrade `gh` from GitHub's official
package repository or use this dependency-free fallback:

```sh
mkdir -p ~/.agents/skills/herdr-cocla
cp -R skills/herdr-cocla/. ~/.agents/skills/herdr-cocla/

# Or install into a target project only:
mkdir -p .agents/skills/herdr-cocla
cp -R /path/to/herdr-cocla/skills/herdr-cocla/. .agents/skills/herdr-cocla/
```

Project-scoped Codex Skills are installed under `.agents/skills/`; user-scoped Skills
under `~/.agents/skills/`. Start a new Codex session after installation. The CLI works
without the Skill; the Skill is the optional policy layer that teaches Codex when and
how to delegate.

## Other agent pairs

The agent that answers is the **worker**; the agent that asks is the **client**.
Any interactive agent you started yourself (Claude Code, Codex, or Muse Code) can be
a client: it only runs `herdr-cocla submit`. The review target (the second positional
argument of `submit`, `wait`, `launch`, `serve`, and `broker restart`) selects the
worker:

| Target | Worker | Session and default queue name |
| --- | --- | --- |
| `opus`, `sonnet` | Claude Code with that model | `<repo>-opus`, `<repo>-sonnet` |
| `claude` | Claude Code, its configured model | `<repo>-claude` |
| `codex` | Codex | `<repo>-codex` |
| `muse` | Muse Code | `<repo>-muse` |

```sh
# From Claude Code or Muse Code: ask Codex
herdr-cocla submit "$PWD" codex 'Review the current diff without editing files.'
# From Claude Code or Codex: ask Muse Code
herdr-cocla submit "$PWD" muse 'Review the current diff without editing files.'
# From Muse Code: ask Claude Code (Opus)
herdr-cocla submit "$PWD" opus 'Review the current diff without editing files.'
```

`submit` starts the worker session and its broker when no broker serves the queue,
then publishes the request. Later submits reuse them. Workers are started without a
Herdr parent, so they keep running after the client that started them exits.
`launch` remains the way to start Codex together with a worker and broker.

Notes:

- Auto-start needs access to the Herdr core and the herdr-cocla state directory. A
  sandboxed client must run `submit` outside its sandbox. Codex needs write access to
  the queue (see `codex_args` above).
- As a client, Muse Code runs `herdr-cocla submit` in its sandbox, which cannot write
  the review queue under `~/herdr-cocla-reviews`. Muse asks for approval to retry
  outside the sandbox. Choose **Always allow outside the sandbox in this workspace (p)**
  once per repository. Muse stores the choice in `~/.config/muse/approval-policy.json`
  (saved command-prefix rules go in its `sandbox_escalation_prefixes`). herdr-cocla never
  writes this approval itself. Workers in `--worktree` worktrees do not add approvals:
  the client keeps running in its own workspace.
- Workers skip the workspace trust dialog for that run without saving the trust: Muse Code
  starts with `--trust-workspace`, Codex with `-c projects={"<dir>"={trust_level="trusted"}, ...}`
  naming the worker's directory and its repository's main checkout. The override replaces
  the whole table for that run: the `~/.codex/config.toml` entries for those directories and
  their parents are carried over (others are left out of that run), and if one of them is
  marked anything but `trusted`, there is no override (`codex_worker_args` naming `projects` wins). Muse Code's "Review plugin hooks" dialog, shown after a plugin's
  hooks are new or changed, is answered with Esc (continue without trusting): the hooks stay
  off in that worker, and trusting them stays your call (`muse plugins approve`).
- Any other startup dialog (an update notice, a sign-in) leaves the request pending. Answer the dialog with
  `herdr-cocla attach SESSION` (the session name is printed by `submit`); the broker
  sends the request once the worker reports `idle` or `done`.
- `launch --worker-model MODEL` or `serve --worker-model MODEL` sets the model of a
  newly started worker session (for example `gpt-5.5` for Codex). Reused sessions keep
  their model. A registered session name always runs the same agent; reusing it for
  another agent fails with `session_agent_mismatch`.
- A Codex worker writes `result.json` outside its workspace. herdr-cocla therefore
  starts it with `--add-dir <state>/jobs` and, unless `codex_worker_args` selects a
  sandbox, `--sandbox workspace-write`. `--sandbox read-only` is refused because
  Codex then exits on `--add-dir`. It also adds `-c check_for_update_on_startup=false`, so an
  update notice does not stop a worker at startup; `codex_worker_args` naming that key wins.
  Codex's "Hooks need review" dialog is answered with Esc (continue without trusting), so the
  hooks do not run in that worker and approving them stays the owner's call.
  Other dialogs that need the owner's decision, such as sign-in, are never answered:
  the job fails with `trust_prompt`, and the loop writes the worker's screen to
  `.loop/owner-inbox.md` and moves on to the next target.
- Muse Code writes `result.json` through its own approval policy. If it asks for
  approval, attach and decide there.
- Worker defaults are configurable with `codex_command`, `muse_command`,
  `codex_worker_args`, and `muse_worker_args`. Worker arguments that bypass approvals
  or the sandbox are rejected.
- Install the Skill for each client: Codex as above; Claude Code with
  `mkdir -p ~/.claude/skills && cp -R skills/herdr-cocla ~/.claude/skills/`;
  Muse Code with `muse skills install skills/herdr-cocla --scope user`.

## Implement jobs

A worker can also implement: edit files in its worktree and run builds and tests, while
the client keeps Git. Enable it once (off by default):

```sh
herdr-cocla config set implement_enabled true
herdr-cocla submit --mode implement /path/to/pr-worktree muse 'Implement ... Run cargo test.'
```

- Use a dedicated, clean worktree per writer, and pass its root as the repo. Dirty
  worktrees, subdirectories and in-progress merges or rebases are refused before sending.
- The worker must not commit, stage, switch branches, merge, rebase, pull, fetch, push, or
  touch pull requests. herdr-cocla checks HEAD, the branch, its upstream and the index
  itself afterwards; any change fails the job with `git_state_changed`.
- The result carries `git_check` (`head_before`, `head_after`, `violations`, and
  `files_changed` from `git status`), `files_changed_observed` on success, and the
  worker's own `verification` list of the commands it ran with their exit codes.
- The client then reviews the diff, commits and pushes, or lets herdr-cocla do it with
  fixed steps (below).
- A Muse Code worker writes the implement result inside the worktree
  (`.herdr-cocla-<job_id>/result.json`), because its sandbox cannot write the jobs
  directory. herdr-cocla moves the file out and removes the directory before the Git check.
- A worker may end its turn while a backgrounded build or test still runs (Muse Code does
  this after a few minutes). herdr-cocla keeps waiting for the result and sends the repair
  prompt only after the worker stays idle without one for `implement_idle_grace_seconds`
  (default 1200).
- Muse Code's sandbox leaves directories such as `.hg/` or `.sl/` holding only
  `.tbh-sandbox-mountpoint.*` markers at the worktree root. herdr-cocla removes such
  untracked marker-only directories before the clean check and before the Git check, and
  lists them in `sandbox_residue_removed`.
- After reinstalling herdr-cocla, running brokers switch to it by themselves: within 30 s,
  between jobs, each re-executes itself in its terminal with the same arguments (brokers
  from 0.5.0 on; restart older ones once). `herdr-cocla broker-restart --all` restarts every
  running broker at once. Every other command already runs the installed code.
- Jobs may take up to `implement_timeout_seconds` (default 3600). Raise
  `HERDR_REVIEW_WAIT_SECONDS` for `submit` to wait that long, or use `wait`.

### Verify, commit and push after the job

```sh
herdr-cocla submit --mode implement /path/to/pr-worktree codex 'Implement ...' \
  --verify 'cargo fmt --check' --verify 'tools/heavy.sh cargo test -p ooxml-pptx' \
  --commit-message-file msg.txt --push
```

These steps run in the `submit` (or `wait`) process itself, with your environment, and only
after the job succeeded and passed the Git check:

- `--verify CMD` (repeatable) runs each command with `sh -c` (`cmd` on Windows) in the worktree root and stops
  at the first failure. The reply gets `verify: [{cmd, exit_code, duration_s, output_tail}]`
  (last 40 lines). Each command may take `verify_timeout_seconds` (default 3600). The
  worker's own `result.verification` is kept apart.
- `--commit-message MSG` or `--commit-message-file PATH` then runs `git add -A` and commits
  with the message as given, trailers included, and adds `commit: {sha, files}`. With no
  changes it adds `commit: {no_changes: true, ...}`. It refuses to commit if HEAD or the
  content differs from what the Git check saw, so pass formatters with `--check`.
- `--push` (needs a commit message) pushes to the branch's upstream, or `push -u origin
  BRANCH` without one, never forced. A rejected push is reported in `push: {ok, remote_ref,
  error}`; nothing is pulled or merged.
- Any failure sets `ok: false` and `post_steps_error`, exits 1, and leaves the worker's
  changes uncommitted (or the commit local, if only the push failed).
- If `submit` stops waiting (exit 3), pass the same options to `wait`.
- Send one job at a time per worktree when using these steps.

### Several workers at once

A client such as Muse Code can lead: send independent parts to several workers without
waiting, then collect each result.

```sh
herdr-cocla submit --no-wait --mode implement --worktree part-a "$PWD" codex 'Implement A ...'
herdr-cocla submit --no-wait --mode implement --worktree part-b "$PWD" opus  'Implement B ...'
herdr-cocla submit --no-wait "$PWD" claude 'Review the design in docs/x.md. Do not edit files.'
# each prints {id, repo, target, wait}; run the wait argv to collect (exit 3: still pending)
herdr-cocla wait "$PWD/.worktrees/proj-part-a" codex review-... --verify 'cargo test' \
  --commit-message-file a.txt
```

- `--no-wait` publishes the request (starting the worker and broker if needed), prints
  `{id, repo, target, wait}` and exits. Post-job steps go on `wait`, not on
  `submit --no-wait`.
- `--worktree NAME` (implement only) creates or reuses `REPO/.worktrees/<repo>-NAME` on
  branch NAME, from REPO's HEAD or `--base REF`. NAME takes lowercase letters, digits, `_`
  and `-`, short enough that the session name `<repo>-NAME-<target>` fits 32 characters. An existing branch NAME is checked out
  instead. `/.worktrees/` is added to the repository's `.git/info/exclude`. Each worktree
  gets its own worker session and queue (`<repo>-NAME-<target>`), so the parts run in
  parallel. One worktree takes one job at a time.
- The worktrees are nested in the checkout on purpose: Claude Code trusts the children of
  a trusted folder, and Codex resolves a worktree's trust to the repository root, so a
  trusted checkout needs no new trust prompt (Muse workers start with `--trust-workspace`).
  Tools that search parent directories (a Cargo workspace member without its own
  `[workspace]`, for example) may see the outer checkout.
- When a part is done, `herdr-cocla stop WORKTREE TARGET --remove-worktree` stops the
  broker (after its current job), kills the worker, forgets the session and removes the
  worktree (never forced; the branch stays). It also works after the worktree is gone. A
  broker also stops by itself within 30 s once its repository or worker is gone.
- `wait --timeout N` waits N seconds. On exit 3 (still pending) or 4 (`broker_dead`: no
  broker serves the queue, so nobody will answer) it prints `{ok: false, id, state,
  job_id}`, with `state` one of `queued`, `running`, `broker_dead`.
- Only one implement job may run in a worktree at a time, whichever the worker; another
  fails with `worktree_busy`.
- A failed reply carries `failure: {cause, retryable}` (for example `trust_prompt`,
  `rate_limit`, `timeout`, `verify`, `policy`, `needs_input`); `retryable` says whether
  another attempt, perhaps by another worker, may succeed. Choosing that worker is up to you.
- `herdr-cocla cancel REPO TARGET REQUEST_ID` withdraws a queued request or cancels its job.
- `herdr-cocla jobs [--state S]` lists jobs with their duration (and Claude Code's rate
  limits when observed). A session you started yourself keeps its worker until you end it with
  `herdr-cocla session stop NAME` (refused while it works, while one of its jobs may still
  finish, and for a session a review queue serves); run it before removing the session's
  worktree. `session start` and `cleanup` also stop idle workers whose directory is gone (an
  unmounted directory counts as gone).
  `herdr-cocla cleanup` also forgets finished workers and removes
  idle queue directories whose repository is gone or that are older than `retention_days`;
  `status` marks a missing repository. `submit` refuses a new worker beyond `max_live_workers` (default 8) live ones.
- On `submit`/`wait`: `--protect PATTERN` fails the job if the worker changed or deleted an
  existing file matching PATTERN (adding files is fine), `--allowed-paths PATTERN` if it
  changed anything outside, and `--keep-tests` if a changed Rust file lost `#[test]`
  functions. `**` spans directories.
- `submit --mode implement --continue-from JOB_ID` sends a follow-up (for example after
  `needs_input` or a failed verify) into the same worktree, which may still hold exactly
  that job's uncommitted changes. Workers' answer directories (`.herdr-cocla-<job>/`) are
  kept out of every Git check through `info/exclude`. When the worktree no longer holds
  exactly those changes (`continue_mismatch`), `loop` resets it and sends a new implement
  with the same feedback, without counting an attempt.
- A worker still working when an implement job runs out of time is interrupted; the error
  says `worker_left_working`.

See [ADR-0007](docs/adr/0007-implement-mode.md), [ADR-0008](docs/adr/0008-post-job-verify-commit-push.md)
[ADR-0009](docs/adr/0009-parallel-clients-and-worktrees.md) [ADR-0010](docs/adr/0010-stopping-and-dead-brokers.md) and
[ADR-0012](docs/adr/0012-unattended-loop-support.md).

## Unattended task loop

`herdr-cocla loop REPO --once` makes one pass over `REPO/.loop/queue.json` and exits; run it
from a systemd user timer every 5 minutes (`docs/systemd/`). Each task is implemented in its
own worktree (branch `loop-<id>`) by its first target, checked by the driver itself (`verify`, `protect`,
`allowed_paths`, fewer Rust `#[test]` functions), committed, reviewed read-only by `review`,
pushed and opened as a pull request. The driver never merges. Collecting an implement job
(its `verify` and commit) runs in a background process, under systemd in its own scope, so a
pass takes seconds even when `verify` queues for an hour; the next pass reads its answer.

```json
{
  "max_parallel": 3,
  "env": {"PATH": "$HOME/.cargo/bin:$PATH"},
  "tasks": [{
    "id": "m1u4", "spec": "docs/tasks/m1u4.md", "depends_on": ["m1u3"],
    "targets": ["muse", "codex", "sonnet"], "review": "codex",
    "verify": "cargo test -p ooxml-pptx", "protect": ["crates/*/tests/**"],
    "allowed_paths": ["crates/ooxml-pptx/**"], "state": "todo"
  }]
}
```

A failed verify or a protect violation goes back to the same worker on its changes; a rate
limit, trust prompt or sandbox block moves to the next target, as does the same failure three
times; eight attempts, or every target used, make the task `failed`. `needs_input` makes it
`blocked_owner`, as does a pull request merged into a branch other than the one it was opened against (a
stacked PR): its dependents would start without its change. When a job's delivery is unknown (for example hc restarted mid-send), the
driver waits up to two hours for the worker's late result and, if it completed, asks the same
worker to finish from it rather than starting over. Both are written to `.loop/owner-inbox.md` and sent to `$HERDR_LOOP_NOTIFY`
(a command; the message is its last argument). Set the task's `state` back to `todo` in
`.loop/state.json` to retry it; keep its `run` entry. The retry resets the worktree to the
branch, so commit to `loop-<id>` first any uncommitted work you want to keep. If the task's
background wait is still verifying, the retry starts after it ends.
`.loop/STOP` or `~/handoffs/STOP` stops new submissions, at most 12 go out an hour
(`max_per_hour`), and five failed tasks in a row set `halted` in `.loop/state.json` until you
remove it. See [ADR-0013](docs/adr/0013-loop-driver.md).

`.loop/queue.json` is yours and can be tracked in Git; the driver never writes it. Its progress
(`state`, `attempts`, `history`, `run`, `reason`, `pr` per task, and `consecutive_failed`,
`halted`) goes to `.loop/state.json`, which it adds to `.git/info/exclude`, and which wins
over the same fields in queue.json. A queue.json from 0.7.2 or earlier, with state in it, is
moved over on the first pass; then strip those fields from queue.json, or a lost
state.json (`git clean -X` removes it) brings the old state back. The driver reads queue.json from REPO's local checkout and never
pulls it: a queue change merged through a pull request takes effect once someone runs
`git -C REPO pull --ff-only`, which no longer conflicts with the loop's progress.

`herdr-cocla loop REPO --check` validates the queue without submitting anything and exits 1 on
a problem: path patterns, duplicate ids, unknown `depends_on`, missing specs, and ids too long.
Each worker session is named `<checkout>-loop-<id>-<target>`, at most 32 characters, for every
target and the review target, so the longest id allowed depends on the repository name and the
longest target name. When max_live_workers is reached, or a session is busy, a submission waits
for the next pass and does not count as an attempt. Nor does a job the worker never took (busy,
not ready, or stopped at a trust prompt); eight of those in a run, or every target refusing it,
make the task `blocked_owner` rather than `failed`. A worker that is still starting up (hc says
nothing was typed, for example under a startup dialog) is `not_ready`, and the broker retries it
for up to ten minutes.

## Quick start

```sh
herdr-cocla session start reviewer --cwd "$PWD"
herdr-cocla attach reviewer       # optional: verify /status and /usage, then detach
herdr-cocla delegate \
  --session reviewer \
  --mode review \
  --task "Review the current diff for correctness and missing tests"
```

The command checks readiness while holding the terminal lock and waits for the exact
turn started by its `hc send --wait`, then
prints a validated JSON result. Human-readable Claude output remains visible in
the real interactive terminal.

## Commands

```text
herdr-cocla doctor
herdr-cocla session start NAME [--agent claude|codex|muse] [--cwd PATH] [--model MODEL]
herdr-cocla session list
herdr-cocla session show NAME
herdr-cocla session stop NAME
herdr-cocla attach NAME
herdr-cocla delegate --session NAME --mode consult|review|investigate --task TEXT
herdr-cocla broker --directory PATH --repo PATH --session NAME
herdr-cocla job get JOB_ID
herdr-cocla job wait JOB_ID
herdr-cocla job cancel JOB_ID
herdr-cocla job recover [JOB_ID]
herdr-cocla config show
herdr-cocla config set retention_days 7
herdr-cocla cleanup
```

Use `--json` either before or after a command.

The default session budget is 25 completed jobs or 24 hours, whichever comes first.
Change `max_session_jobs` and `max_session_age_hours` with `config set`.
`max_context_percent` must remain zero because current `hc` status does not expose a
stable context percentage; non-zero values fail validation instead of being ignored.

For a best-effort, bounded wake-up message to another verified hc terminal, pass
`--callback-terminal TERMINAL` to `delegate`. The result artifact remains authoritative.

## Shared-directory reviews from Codex

The broker runs on Linux or macOS in a regular terminal on the herdr-core host.
Codex needs read and write access to the shared directory as the same user.
Use a local filesystem that delivers native change notifications. The broker
registers a Watchdog observer before scanning existing requests, then scans
when notified. If the filesystem does not deliver an event for a published
request, restarting the broker scans for it again.
The broker uses the registered session and its normal Claude Code permissions.
Review mode instructs Claude to leave project files untouched and uses the
existing job artifact for the review result. Use a shared directory controlled
by you and submit review prompts you trust.

### Launch Codex, Claude and the broker together

From the target repository, after installing the current CLI, run:

```sh
herdr-cocla launch
```

Launch defaults to the current directory and Opus. To override either default,
pass `launch REPO` or `launch REPO sonnet`. In this example, the launcher starts
new sessions with `claude --model opus` and reuses
`herdr-cocla-opus` if it is already registered and live. Reused sessions keep
their current model. Add `--attach` to check the model or complete first-time
Claude Code setup, then detach with **Ctrl + `\`**.

The launcher starts the broker in its own Herdr terminal, waits for it to be
ready, then opens Codex in another Herdr terminal in the target repository.
Detaching from Codex leaves both terminals running. The launcher prints the
broker terminal address for checking its logs with `hc attach ADDRESS`.
After exiting Codex, run the same `herdr-cocla launch` command again. Launch reuses
a running broker for the same repository and Claude session, starts any missing
components, and attaches to the repository’s managed Codex terminal. It starts
a new Codex terminal when the previous one has exited. To adopt an existing
local Codex terminal in the repository, run `herdr-cocla launch --adopt-codex ID`.
A reused Codex keeps its original startup arguments. A broker without identity
metadata needs a one-time migration. Use `status` to locate the queue and
follow the restart procedure below. Resolve any Claude
Code permission prompt in its own terminal with `herdr-cocla attach SESSION`.

Store default Codex arguments with `config set`. Use a JSON array with one
entry per argument. The setting is saved as a TOML array in the config file.

```sh
herdr-cocla config set codex_args '["--sandbox","workspace-write","--ask-for-approval","never","-c","sandbox_workspace_write.network_access=true"]'
```

To replace the saved arguments for one launch, put the Codex arguments after
`--`. Put herdr-cocla options before it. A trailing `--` with no arguments
clears the defaults for that launch.

```sh
herdr-cocla launch --reuse-broker -- --sandbox workspace-write --ask-for-approval never -c 'sandbox_workspace_write.network_access=true'
```

From Codex, the same CLI publishes the request and waits for its JSON result:

```sh
herdr-cocla submit "$HOME/src/herdr-cocla" opus \
  'Review docs/adr/0002-project-broker-supervision.md without editing files.'
```

If waiting is interrupted or times out, use
`herdr-cocla wait "$HOME/src/herdr-cocla" opus REQUEST_ID`.
The default queue is `~/herdr-cocla-reviews/<repo>-<model>`. Set
`HERDR_REVIEW_QUEUE` explicitly in both environments to use an existing queue
for the same session and model. The `serve` subcommand starts the broker in the
current terminal and leaves Codex startup to the caller.

### Start the broker and publish requests manually

From the local terminal, use an existing `herdr-cocla` session registered for
`~/src/manga-face`. If you need a session, run
`herdr-cocla session start sonnet-review --cwd "$HOME/src/manga-face" --model sonnet`.
The broker uses the model already selected in that session.

```sh
herdr-cocla broker \
  --directory "$HOME/herdr-cocla-reviews/manga-face" \
  --repo "$HOME/src/manga-face" \
  --session sonnet-review
```

After the broker reports that it is listening, publish the request from Codex.
This example asks Sonnet to review the landmark-fitting and release rules in
manga-face ADR 0002.

```sh
queue="$HOME/herdr-cocla-reviews/manga-face"
request_id="adr-0002-sonnet-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
tmp=$(mktemp "$queue/requests/.request.XXXXXX")
cat > "$tmp" <<EOF
{"id":"$request_id","task":"Review docs/adr/0002-reference-guided-faces.md. Check the landmark-fitting assumptions and release rules for contradictions and missing edge cases. Cite file sections and report findings without editing project files."}
EOF
mv "$tmp" "$queue/requests/$request_id.json"
printf '%s\n' "$queue/results/$request_id.json"
```

Once the printed result path exists, read it with `cat "$queue/results/$request_id.json"`.
The request may contain only `id` and `task`. The ID must match the filename stem,
start with an ASCII letter or digit, and contain at most 64 letters, digits,
underscores, or hyphens. Use a fresh ID for each review. A result with `ok: true`
contains the validated `result` with status `completed`. Other replies contain
either a validated non-completed `result` or an `error`. Files with unusable IDs
in their names are reported in `rejected/`.

### Notify the requesting Codex terminal

From the herdr-core host, use `hc ls` to confirm the local terminal ID of the
running Codex session. Start the broker with that ID, for example `t22`:

```sh
herdr-cocla broker \
  --directory "$HOME/herdr-cocla-reviews/manga-face" \
  --repo "$HOME/src/manga-face" \
  --session sonnet-review \
  --notify-terminal t22
```

Codex publishes the same request JSON in `requests/`. After the broker publishes
the result, Codex receives a short `HERDR_COCLA_REVIEW` message with the ID,
status, and path. Codex reads the JSON at that path through the shared filesystem.
The status is `completed`, `failed`, or `interrupted_unknown`. If the terminal
closes or delivery fails, the result stays in `results/` and can be read
directly. The broker does not retry notifications or replay existing results
after restarting.

Keep `results/` and `inflight/` intact. The broker uses them to recognize IDs
it has already accepted. If it stops during dispatch, restart it with the same
directory. It publishes `interrupted_unknown` for any unfinished dispatch and
does not send the task again. Use the result's `job_id` with
`herdr-cocla job recover JOB_ID` and `herdr-cocla job get JOB_ID` on the host.
If the job is unknown or still active, inspect the session or wait for it to
settle before deciding whether to submit a new ID.

## Recovery and live compatibility

`doctor` checks the executables and billing-routing environment. To verify startup
and socket access, run `herdr-cocla session start reviewer --cwd "$PWD"` in the
environment that will use the CLI. If Codex denies Unix socket access, run
`session start`, `attach`, and `delegate` from a regular local terminal on the
herdr-core host. Codex needs permission to connect to the socket even if the core
is already running.

`job recover` inspects persisted jobs after an orchestrator or herdr-core restart. It
never resubmits an uncertain task. A core-generation mismatch becomes
`interrupted_unknown`; a completed artifact is validated and finalized.

Unit tests use fake hc processes. To probe a real, already-running Claude terminal:

```sh
HERDR_COCLA_LIVE_TERMINAL=t24 python -m unittest tests.test_live -v
```

Before enabling automation for a new Claude Code/herdr-core pair, attach and verify the
resting, working, completed-turn, and permission-dialog states. Permission dialogs must
remain human-controlled; herdr-cocla does not type approvals or enable bypass flags.

## Herdr naming

This project targets current `herdr-core`, its `hc` CLI, and optionally Herdr.app as a
viewer. It does not use the legacy Herdr TUI socket API.

## Safety model

- The target is a real interactive Claude Code PTY, visible via Herdr.app or
  `herdr-cocla attach`.
- Results use one private JSON artifact per job; terminal screen scraping is not
  the result protocol.
- Jobs targeting the same terminal are serialized with an atomic lock.
- Missing/unknown agent status fails closed.
- Read-only modes are policy, not an OS sandbox. Write-capable delegation is not
  included in this release.
- Prompts and results still go to the respective vendors through their official
  CLIs and may remain in vendor-owned histories.

See [ADR-0001](docs/adr/0001-interactive-claude-delegation-over-herdr-core.md)
for the complete decision and threat model.


### Inspect and restart review brokers

`herdr-cocla status` lists review queues and their Herdr terminals. Add
`--queue PATH` for a queue outside the defaults or `--json` for structured
output. When Herdr is unavailable, status still reports the queue files it
can read. Use `HC_SOCKET` if Herdr uses a custom local socket.

Run `herdr-cocla broker restart REPO` to stop a managed broker after its
current review and restart it on the same queue. For a manually configured
queue, add `--directory PATH --session NAME`. If the wait times out, run
the same command again to finish the restart. For an older broker without
the stop protocol, pause submissions and stop it from its host terminal
before running the restart command.

Use `herdr-cocla launch --no-attach --json` to prepare the review workflow
and get terminal IDs without taking over a terminal. New managed Claude
sessions use local lifecycle hooks. The observation records contain state
metadata and attempt IDs. For optional model and usage observations, set
`HERDR_COCLA_STATUSLINE_COMMAND` to a status-line command you already use
before creating a new session. Its display output is preserved.

For `status`, `broker restart`, and noninteractive `launch`, exit code 0
means success, 1 means a partial status snapshot, 2 means invalid arguments
or an invalid target, 3 means the restart wait expired, and 4 means an
operational failure. With `--json`, the result or error goes to stdout.
Verified preflight contention keeps the head request queued for up to ten
minutes, with delays capped at 30 seconds.
