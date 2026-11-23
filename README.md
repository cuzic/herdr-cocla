# herdr-cocla

`herdr-cocla` lets Codex delegate a bounded task to an ordinary interactive
Claude Code session running in `herdr-core`.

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
herdr-cocla session start NAME [--cwd PATH]
herdr-cocla session list
herdr-cocla session show NAME
herdr-cocla attach NAME
herdr-cocla delegate --session NAME --mode consult|review|investigate --task TEXT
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

## Recovery and live compatibility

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

