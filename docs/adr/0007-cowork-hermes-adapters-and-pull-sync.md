# ADR-0007: Cowork + Hermes adapters, and pull-based sync

- Status: Accepted
- Date: 2026-11-26
- Builds on [ADR-0005](0005-multi-source-codex-adapter.md) (adapters)
  and [ADR-0006](0006-multi-machine-ingestion.md) (machines).
- Closes BACKLOG "#A Private remote + auto-push" with a different
  transport than the one that item assumed.

## Context

Three hosts run agents (a laptop and two always-on Mac minis). Two
of them had been capturing Claude Code + Codex daily for months, but
each archive stayed on its own disk: ADR-0006 made the layout
mergeable and stopped there. Meanwhile the agents actually in use
had moved on — most conversations on the minis happen in Hermes, and
desktop work happens in Claude Cowork. Neither was captured.

A second, quieter problem: the laptop's archive had split into four
machine subtrees (the real name, `mac`, `mac-fritz-box` and one
inherited from a migration) because `socket.gethostname()` on macOS returns
whatever the current network's DHCP/DNS assigns.

## Decision

### 1. Cowork is the Claude parser pointed at a different directory

Cowork runs a private Claude Code per session and leaves a standard
transcript at
`local-agent-mode-sessions/<org>/<acct>/local_<id>/.claude/projects/*/*.jsonl`.
`cowork_parser.py` finds those files, delegates to `parser.parse_file`
(structural drops included), and relabels records `source="cowork"`.
The project name comes from the first user-selected folder in the
sibling `local_<id>.json`, because the real cwd is a sandbox path
with a random codename. The parallel `audit.jsonl` (same turns, SDK
stream format, HMAC-chained) is ignored — parsing it would mean a
second parser for no extra content.

### 2. Hermes is read from SQLite, read-only, filtered in SQL

Hermes keeps every surface — CLI, TUI, desktop app, web UI, Slack /
Discord / Telegram gateways, cron, sub-agents — in one
`~/.hermes/state.db` (plus `profiles/<name>/state.db`), told apart by
`sessions.source`. One adapter therefore covers "Hermes", "Hermes
TUI" and the web UI; the surface shows up as the project
(`hermes-tui`, `hermes-webui`, …) when the session has no cwd.

Two properties of this store shaped the adapter:

- **Size.** One host's main DB is 12 GB. Unlike the JSONL adapters,
  `daily` cannot re-read everything: it passes the target day as an
  epoch window and the adapter selects only sessions with a message
  inside it (then loads those sessions whole, preserving the
  cross-day re-render rule).
- **Noise.** Automated sources (`tool`, `cron`, `subagent`, `eval`,
  …) outnumber conversations by two orders of magnitude.
  `[hermes].exclude_sources` defaults to dropping them; `legacy-*`
  is always dropped.

The DB is opened `mode=ro`; we never write to an agent's store.
Structural drops key on the `terminal` / `read_file` tool calls the
same way the other adapters key on Bash / Read, plus three Hermes
shapes found in review: `search_files` with a credential `file_glob`,
`execute_code` touching `os.environ`, and `process` polls (the output
of an earlier background command — blanked for the rest of a session
once any call in it was dropped). Known gap: `session_search` /
`memory` results can quote older sessions' raw tool output; only the
regex layer covers those.

Hermes session ids start with the date (`YYYYMMDD_HHMMSS_<hex>`), so
filenames for this source use the id's last 8 characters, not the
first.

### 3. Sync is a pull over rsync+ssh, not a git remote

`ai-session-capture pull [HOST…]` rsyncs `sessions/` and `daily/`
from each host's data dir, then upserts every *foreign* machine's MDs
into the index. It deliberately does not run the full from-disk
rebuild: that would collapse this machine's per-day rows into one row
per session and leave readers looking at an empty index mid-rebuild.
`daily` does the same for `[sync].hosts` after its own capture.

Rules baked into the command rather than left to the operator:

- only regular `*.md` files travel (`rsync -rt`, not `-a`: no
  symlinks, and modes come from the local umask, not the remote);
- this machine's own subtree is excluded, so a remote cannot
  overwrite local captures;
- no `--delete` — a remote pruning its archive doesn't prune ours;
- a failed host is logged and skipped; it never fails `daily`.

### 4. Machine identity on macOS comes from `LocalHostName`

`resolve_machine_name` now asks `scutil --get LocalHostName` on
macOS before falling back to `gethostname()`. Explicit
`[machine].name` still wins.

## Rationale

**Why pull, not push-to-git.** BACKLOG #A left the transport open
(Syncthing / SSH hub / private GitHub). The hosts already share a
tailnet with working SSH, so rsync needs no new account, deploy key,
daemon or third party holding the archive. It is also one-directional
by construction: the minis need no credentials for the laptop. A git
remote stays possible later — the layout is unchanged — but nothing
today needs history or a fourth copy.

**Why inside the CLI instead of a shell alias.** The earlier design
note said "transport is out of scope". In practice the safety rules
above are exactly what a hand-written alias gets wrong (the archive
already contained a stray nested `<machine>/` directory
from a mistyped rsync), and folding it into `daily` means one
scheduled job instead of two racing on the index.

**Why not a separate `hermes-webui` source.** The third-party web UI
talks to the same Hermes backend; its sessions are rows in
`state.db` with `source='webui'`. Only sessions that never reached
the backend exist solely in its own JSON files.

## Consequences

- `KNOWN_SOURCES` is now `claude, codex, cowork, hermes`. Adding the
  fourth and fifth adapter did not touch redact / render / search /
  mcp_server — the ADR-0005 claim held.
- `daily` now depends on `rsync` + `ssh` being on PATH **only** when
  `[sync].hosts` is set. Default config never touches the network.
- Hermes schema drift is a new failure surface: the adapter probes
  optional columns and a broken DB is logged and skipped, but a
  renamed core column would silently capture nothing for that DB.
  The per-source counts in `run.log` are the tripwire.
- Full `backfill` on a multi-GB Hermes DB loads every non-excluded
  session into memory once. Acceptable as a one-off; if it stops
  being so, stream per session.
- A machine whose archive was fragmented by the old hostname logic
  needs a one-time manual merge; `migrate-machine` deliberately
  refuses to merge into an existing subtree.
