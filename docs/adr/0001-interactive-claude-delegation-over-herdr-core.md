# ADR-0001: herdr-core 上の対話型 Claude Code への委任プロトコル

- Status: Accepted
- Date: 2026-11-22
- Decision owners: herdr-cocla maintainers
- Scope: macOS, Linux, and Windows environments supported by `herdr-core` (`hc`)

## Context

This project lets an OpenAI Codex session act as the primary coding agent and delegate
bounded consultation, review, investigation, and implementation tasks to an official
Claude Code CLI process.

The integration must preserve each vendor's normal CLI authentication. In particular,
Claude Code must run as a normal interactive `claude` process authenticated with the
user's Claude subscription. The project must not:

- call the Anthropic API directly;
- require or inspect an `ANTHROPIC_API_KEY`;
- extract, copy, refresh, or reuse Claude OAuth credentials;
- impersonate Claude Code or call private Anthropic endpoints;
- use `claude -p`, the Claude Agent SDK, or another headless execution path;
- claim that an unofficial integration is endorsed by Anthropic, OpenAI, or Herdr.

This distinction is material. Headless execution and interactive Claude Code can be
metered or consented differently, and users may deliberately want their ordinary
interactive subscription allowance rather than API or usage-credit billing.

The runtime target is the current Herdr architecture:

- `herdr-core` owns persistent terminals;
- `hc` is its command-line client;
- Herdr.app is an optional graphical client of `herdr-core`.

The legacy Herdr TUI (`herdrdev/herdr`, command `herdr`) uses a different server and
protocol. It is not an implementation target for this ADR. A future adapter may support
it, but it must be named and packaged separately.

## Problem

`hc` already provides most of the required process lifecycle:

- start a persistent interactive Claude Code terminal;
- preserve it after the invoking client disconnects;
- send prompts and keys;
- observe agent state and turn completion;
- wait for a child agent;
- attach a human to the real terminal;
- read the rendered screen and scrollback;
- send a message from a child terminal to its parent.

However, `hc read` returns a rendered terminal snapshot, not a semantic transcript.
It accepts a number of history lines but does not expose an output cursor, byte offset,
or `--since` token. Comparing two snapshots is unreliable because a full-screen TUI can
redraw spinners, status lines, wrapped text, and the alternate screen.

The event stream has monotonically increasing `seq` values, but those identify terminal
lifecycle and status events, not output positions. A turn counter can prove that a turn
ended, but it cannot retrieve the answer belonging to that turn.

The integration therefore needs a result channel that is independent of terminal
rendering while keeping the interactive terminal as the authoritative Claude session.

## Decision

We will use a two-channel protocol:

1. **Control channel:** `hc` manages the interactive Claude Code terminal, delivers a
   task, waits for state changes, and sends a short completion notification to the
   parent.
2. **Result channel:** Claude Code writes one structured result artifact per delegated
   job. Codex reads that artifact explicitly after receiving the notification.

`hc read` remains a diagnostic and human-observation surface. It is not the normal
machine-readable result transport.

### Runtime topology

```text
Codex (parent agent)
  |
  | hc run / send / wait / file read
  v
herdr-core
  |
  +-- persistent PTY: ordinary interactive `claude`
        |
        +-- visible and attachable in Herdr.app or `hc attach`
        +-- writes a result artifact for each delegated job
        +-- sends a short result notification to the parent
```

Codex itself does not have to run inside an hc-managed terminal. The orchestrator always
addresses the Claude terminal explicitly. A child-to-parent terminal message is only a
best-effort wake-up optimization when the caller has supplied a verified callback
terminal address; it is not required for correctness.

### One interactive session, many jobs

The default mode reuses one long-lived Claude Code terminal per project and role. This
preserves conversational context and lets a human attach to the same session. A caller
may request an isolated terminal for work that should not share context.

A terminal must not execute two jobs concurrently. The orchestrator must serialize jobs
per terminal or create separate terminals. Parallel jobs require distinct terminals and,
for write-capable work, distinct Git worktrees.

Serialization is enforced with a per-terminal advisory lock under the state root. The
lock covers terminal-state validation, `hc send --wait`, result validation,
and job finalization. A second orchestrator process must fail with `session_busy` or wait
for that lock according to an explicit caller option. A check followed by an unlocked
send is not permitted.

### Job identity

Every delegation receives a caller-generated, opaque job ID. The recommended format is
a UUIDv7. Human-readable labels may accompany it, but neither filenames nor protocol
decisions may depend on a task title supplied by a model or user.

Example:

```text
019b0f62-6bd6-7c82-a996-5ab67d12c6fd
```

### State directory

Result artifacts live outside the repository by default:

```text
${XDG_STATE_HOME:-$HOME/.local/state}/herdr-cocla/
  jobs/<job-id>/request.json
  jobs/<job-id>/result.json
```

On Windows, the implementation uses the platform state/config directory rather than
expanding the Unix fallback literally.

The state root must be owned by the current user. On Unix, directories are created with
mode `0700` and files with mode `0600`, subject to platform capabilities. The project
must never place results in a repository unless the user explicitly configures that
behavior.

### Request envelope

Before sending the interactive prompt, the orchestrator writes `request.json`:

```json
{
  "protocol_version": 1,
  "job_id": "019b0f62-6bd6-7c82-a996-5ab67d12c6fd",
  "created_at": "2026-11-22T18:00:00Z",
  "mode": "review",
  "working_directory": "/absolute/path/to/project",
  "permission": "read_only",
  "task": "Review the current change for correctness and missing tests.",
  "result_path": "/absolute/state/path/jobs/019b.../result.json"
}
```

The first protocol version supports these modes:

- `consult`: answer a bounded question;
- `review`: return findings without modifying files;
- `investigate`: inspect the project and report evidence;
- `implement`: modify files only when explicitly authorized.

`permission` is an orchestration policy and audit field, not an operating-system
sandbox. The project must not describe it as containment. Implementations should use
Claude Code's normal permission controls and separate worktrees where isolation matters.

The common result envelope documented below is normative for protocol version 1. Modes
may add optional fields, but they may not change the meaning or type of common fields.
Mode-specific schemas may be introduced only in a later protocol version or as backward-
compatible extensions.

### Prompt contract

The prompt sent with `hc send` includes:

- the job ID;
- the absolute request and result paths;
- the requested mode and permission;
- the task;
- an optional, caller-verified callback terminal address;
- a requirement to keep normal conversational output visible in the Claude terminal;
- a requirement to write the final machine-readable result exactly once;
- the short notification command to run after the result is complete.

The prompt must state that writing `result.json` and notifying the parent are part of the
task. It must not ask Claude to expose credentials, hidden reasoning, or private session
data.

### Result envelope

Claude writes a temporary file in the same job directory and renames it atomically to
`result.json`. The final shape is:

```json
{
  "protocol_version": 1,
  "job_id": "019b0f62-6bd6-7c82-a996-5ab67d12c6fd",
  "status": "completed",
  "completed_at": "2026-11-22T18:04:12Z",
  "summary": "The retry path can submit the charge twice after a timeout.",
  "findings": [
    {
      "severity": "important",
      "title": "Retry is not idempotent",
      "body": "The timeout path repeats the charge without an idempotency key.",
      "location": {
        "path": "src/billing/client.ts",
        "line": 87
      }
    }
  ],
  "questions": [],
  "files_changed": [],
  "verification": [],
  "error": null
}
```

Valid terminal statuses are:

- `completed`;
- `needs_input`;
- `blocked`;
- `failed`;
- `cancelled`.

The orchestrator validates at least:

- JSON parses successfully;
- `protocol_version` is supported;
- `job_id` exactly matches the requested job;
- `status` is recognized;
- paths are relative project paths where the schema requires them;
- the final file is a regular file inside the expected job directory;
- size is below a configured limit.

Model-written claims such as test success remain claims. They are not authoritative
unless the orchestrator independently observes and records the command and exit code.

### Completion notification

After the atomic result write, Claude sends a bounded message to the parent terminal:

```text
HERDR_COCLA_RESULT v=1 job=019b0f62-6bd6-7c82-a996-5ab67d12c6fd status=completed
```

When the orchestrator itself is running in an hc terminal, it may resolve its own address
and include that trusted address in the prompt. The implementation must not assume that
herdr-core exports a parent-terminal environment variable. When a callback address is
present, the prompt may instruct Claude to run:

```sh
hc send "<verified-callback-terminal>" \
  "HERDR_COCLA_RESULT v=1 job=<job-id> status=<status>"
```

The notification contains no answer body or repository content. Its purpose is only to
wake the parent and identify the artifact to read.

The parent must treat the notification as untrusted input. It derives the artifact path
from its own job registry, never from a path embedded in the notification.

### Waiting and recovery

The normal sequence is:

1. create the job directory and request envelope;
2. acquire the per-terminal lock;
3. record the target terminal, current turn counter, and core-process generation;
4. while still holding the lock, require the Claude semantic state to be `idle` or
   `done`, then send the prompt with `hc send <terminal> <prompt> --wait`, so the wait
   is tied to the turn started by this send rather than the next arbitrary turn;
5. validate and read `result.json`;
6. return the result to Codex;
7. release the lock;
8. retain or delete the artifact according to the configured retention policy.

The callback notification may wake an hc-managed caller early, but it never replaces the
send-specific wait and artifact validation.

`hc send --if idle` is deliberately not used: current herdr-core reports a resting
Claude Code composer as `done`, while `--if` accepts only `idle` or `working`. The
orchestrator's status check and per-terminal lock provide the compare-before-send guard.

Automated delivery requires the Claude terminal to report a recognized semantic status
through herdr-core. If status is absent or unknown, the orchestrator must not guess that
the composer is ready or that a permission dialog is absent. It reports
`agent_status_unavailable` and requires a human to attach and submit the task, unless the
user has explicitly enabled an unsafe/manual compatibility mode. That mode is off by
default and cannot be used for write-capable jobs.

A turn ending without a valid result is `protocol_incomplete`, not success. The
orchestrator may send one bounded repair prompt that names the missing or invalid field.
It must not start an unbounded retry loop.

If the process or orchestrator restarts, the request file is the recovery record. A
recovery command can inspect jobs without results, check their terminal IDs and turn
counters, and either resume waiting or mark them interrupted. Recovery must not resubmit
a task automatically when it cannot prove whether Claude already acted on it.

The registry also stores a core-process generation marker, obtained from server status.
Event sequence and turn counters are meaningful only within the generation in which they
were observed. If herdr-core restarted, or the generation cannot be proven identical,
recovery treats the job as `interrupted_unknown` and relies on the artifact and human
inspection; it does not compare counters or resubmit the prompt.

### Human interaction

The Claude terminal remains a normal interactive session. A human may attach with
Herdr.app or `hc attach`, inspect the conversation, answer permission dialogs, or
interrupt work.

The orchestrator must not blindly type into a `blocked` terminal. A blocked permission
dialog is not a text prompt. Approval requires a human or an explicit, state-checked
control operation. The default public package must not enable permission bypass flags.

This safety rule depends on Claude Code emitting semantic status that herdr-core can
observe. Phase 1 live compatibility tests must verify `idle`, `working`, completed-turn,
and permission-dialog behavior for every supported Claude Code/herdr-core version pair.
Until that probe passes, automated delegation is unavailable rather than degraded to
screen guessing.

### Session lifecycle and context growth

Long-lived sessions are reused only within a configured budget. Defaults are documented
in the public configuration and cover maximum job count, maximum session age, and a
maximum observed context threshold where available. When a budget is reached, the
orchestrator marks the session `recycle_required`; it does not silently run `/clear` or
`/compact` inside an unrelated job. A user or explicit maintenance command may compact,
archive, or replace the session.

### Optional append-only event log

Protocol version 1 does not require a shared log. A future implementation may append
validated job summaries to a JSONL audit log. If it does, `hc file read --offset` and
`--limit` provide line-oriented incremental reads. This is intentionally separate from
`hc read`, whose terminal output has no stable line cursor.

One-result-file-per-job remains the source of truth because it avoids partial JSONL
records, concurrent append coordination, and ambiguous offsets after log rotation.

## Public interfaces

The initial public CLI should expose behavior rather than raw terminal scraping:

```text
herdr-cocla doctor
herdr-cocla session start [--name NAME] [--cwd PATH]
herdr-cocla session list
herdr-cocla delegate --session NAME --mode review --task TEXT
herdr-cocla job get JOB_ID
herdr-cocla job wait JOB_ID
herdr-cocla job cancel JOB_ID
herdr-cocla attach SESSION
herdr-cocla config show
herdr-cocla config set KEY VALUE
```

Machine-readable output uses versioned JSON. Human-readable output may change without a
protocol version bump.

A Codex Skill is provided as a thin policy layer over this CLI. It teaches Codex when to
delegate, how to bound context, and how to consume the result. The Skill must invoke the
CLI rather than duplicate lifecycle logic in prose or shell fragments.

An MCP server may be added later. It will call the same library and job protocol; it
must not introduce a second Claude execution path.

User configuration lives at the platform configuration directory (on Unix,
`${XDG_CONFIG_HOME:-$HOME/.config}/herdr-cocla/config.toml`). It includes artifact
retention, session lifecycle budgets, timeouts, and executable overrides. Retention is
finite by default; the initial proposed default is seven days, subject to validation in
Phase 1 usability testing.

## Authentication and billing safeguards

The project starts `claude` with no `-p` flag and does not provide credentials. Before
first use, `doctor` must:

- find the configured `claude` and `hc` executables;
- print the exact executable paths and versions;
- warn if any maintained billing or routing override is present in the environment
  inherited by Claude, including API keys, auth-token/base-URL overrides, and
  Bedrock/Vertex routing configuration;
- explain that Claude Code's `/status` and `/usage` are the authority for the active
  account and allowance;
- require the user to authenticate interactively if Claude Code is signed out;
- state that the project cannot guarantee vendor billing behavior.

On Windows, `doctor` also checks any shell dependency required by enabled templates or
quoted-command features. The core implementation uses argv-based commands and must not
introduce a shell dependency merely to launch Claude or hc.

The project must not parse credential files to infer authentication. It may record a
user attestation that `/status` showed the intended subscription, but that attestation
is informational and expires when the session or executable changes.

## Security and privacy

- Commands are launched as argument arrays, not interpolated shell strings.
- Job IDs are generated by trusted code and validated before use in paths.
- Result paths are created by the orchestrator and never accepted from model output.
- Result files may contain proprietary code and review findings; retention defaults are
  documented and configurable.
- The project does not upload telemetry, prompts, results, or credentials by default.
- The Claude and Codex CLIs still send task material to their respective vendors under
  the users' own accounts and policies.
- Terminal output and vendor-owned session history are outside the artifact retention
  mechanism.
- Write-capable parallel jobs use dedicated Git worktrees by default.
- Destructive repository actions, pushes, merges, and pull requests require separate
  explicit authorization and are outside the initial protocol.

## Alternatives considered

### Parse the delta between two `hc read` snapshots

Rejected as the primary protocol. It is simple but conflates terminal rendering with
conversation structure. Full-screen redraw, wrapping, scrollback truncation, spinners,
and alternate-screen behavior make the delta nondeterministic.

It remains useful for diagnostics and compatibility tests.

### Add line numbers or a cursor to `hc read`

Not selected as a project prerequisite. A stable output cursor would need to describe
raw PTY bytes or emulator mutations, neither of which identifies a Claude response.
Even if herdr-core adds such an API, a structured result artifact is still easier to
validate and recover.

### Consume a live ANSI terminal stream

Rejected for the initial implementation. Maintaining an observer can capture bytes
after attachment, but replaying terminal control sequences still does not yield a
reliable semantic answer. It also makes process restarts and reconnects harder.

### Have Claude send its full answer with `hc send`

Rejected. Long multiline content can be truncated, interpreted by the parent's TUI,
pollute its conversation, or accidentally answer a dialog. Notifications are therefore
short and content-free.

### Use one shared JSONL result queue

Deferred. Line offsets are convenient, but concurrent append, partial records, log
rotation, and recovery add coordination that one-result-file-per-job avoids.

### Use `claude -p` or Claude Agent SDK

Rejected. These are non-interactive execution paths and do not meet this project's
billing and session-observability requirements, even when they reuse official binaries
or OAuth login.

### Read or reuse Claude OAuth tokens

Rejected. It violates the trust boundary, creates account risk, and is unnecessary when
the official interactive CLI can authenticate itself.

### Depend on the legacy Herdr TUI socket API

Rejected for the core package. The legacy TUI and current herdr-core are separate
backends. Supporting both behind an undocumented compatibility layer would obscure the
runtime and recovery guarantees.

## Consequences

### Positive

- Claude remains an ordinary, visible, interactive subscription-authenticated CLI.
- Codex receives bounded, schema-validatable results without copying between windows.
- Human operators can inspect and take over the real Claude session.
- Results survive terminal redraws, client disconnects, and orchestrator restarts.
- The protocol is testable with fake terminals and fake result writers.
- A future Codex Skill, MCP server, and other clients can share one implementation.

### Negative

- The protocol relies on Claude following the artifact-write instruction.
- A result file is an additional local copy of potentially sensitive material.
- Turn completion and artifact completion are two signals that must be reconciled.
- Interactive TUI automation is less deterministic than an official machine API.
- Vendor updates may change hooks, terminal state reporting, prompts, or billing.
- `permission: read_only` is not an OS sandbox.
- Process cleanup and descendant behavior differ by operating system; compatibility and
  survival claims are tested and documented per platform rather than inferred from one.

## Implementation plan

### Phase 1: read-only vertical slice

- Implement `doctor`, session start/list/attach, and one-job result directories.
- Support `consult`, `review`, and `investigate` only.
- Generate and validate protocol version 1 request/result envelopes.
- Use short parent notifications and bounded waits.
- Add per-terminal cross-process locking.
- Add fake-`hc` and fake-`claude` tests plus opt-in live tests that verify Claude Code's
  semantic status, completed turns, and permission-dialog behavior.

### Phase 2: recovery and packaging

- Persist a minimal job registry with target terminal and turn metadata.
- Add interrupted-job recovery and retention cleanup.
- Publish the Codex Skill and installation diagnostics.
- Document Herdr.app, headless `hc`, local, and remote-machine workflows.

### Phase 3: controlled implementation jobs

- Add `implement` behind explicit configuration.
- Create a distinct Git worktree per concurrent writer.
- Capture repository diffs independently of Claude's summary.
- Keep commit, push, merge, and PR creation outside delegated authority by default.

### Phase 4: optional MCP facade

- Expose session and job operations over stdio MCP.
- Keep the CLI/library as the sole implementation of process and artifact semantics.
- Preserve interactive `claude` as the only Claude execution path.

## Acceptance criteria

The decision is implemented when:

1. Codex can start or reuse an interactive Claude Code terminal through `hc`.
2. A user can attach to that terminal and verify it is a normal interactive session.
3. Codex can delegate a review and receive only that job's validated result without
   parsing terminal output.
4. Two sequential jobs in one Claude session cannot return each other's artifacts.
5. Two parallel jobs in different terminals cannot overwrite each other's artifacts.
6. Two concurrent orchestrator processes targeting one terminal cannot both submit a
   job; one waits or receives `session_busy`.
7. A human-entered turn cannot be mistaken for the turn started by a delegated job.
8. A turn that ends without a valid result fails visibly and does not masquerade as
   success.
9. Restarting the orchestrator or herdr-core does not automatically duplicate an
   uncertain task.
10. Missing or unknown semantic agent status fails closed and does not blindly type into
    the terminal.
11. The default package never invokes `claude -p`, the Agent SDK, a provider API, or a
   credential-reading path.
12. Documentation clearly distinguishes herdr-core/`hc` from the legacy Herdr TUI.
13. `doctor` warns about inherited billing/routing overrides and directs the user to
    Claude Code's own `/status` and `/usage` displays.

## Open questions

- Which Claude Code status integration is sufficiently stable to ship, and what is the
  fallback when the process reports no semantic status?
- What default retention period best balances recovery with local data minimization?
- Can herdr-core eventually expose a first-class child-to-parent structured message
  channel, removing the short terminal notification without coupling to screen output?

## References

- herdr-core repository and `hc` command documentation:
  <https://github.com/herdrdev/herdr-core>
- herdr-core protocol schema and event sequence semantics:
  <https://github.com/herdrdev/herdr-core/tree/master/schema>
- Herdr.app repository:
  <https://github.com/herdrdev/herdr-app>
- Legacy Herdr TUI repository, explicitly not the runtime targeted here:
  <https://github.com/herdrdev/herdr>

