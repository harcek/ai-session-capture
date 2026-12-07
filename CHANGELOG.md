# Changelog

Follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
version numbers are semver-ish (0.x while the layout settles).

## [Unreleased]

### Added

- **`coverage` command.** Read-only reconciliation of each agent's
  store against the archive: per source, how many sessions with
  content exist, how many are archived, how many are pending (started
  today) and which are missing. Exits 1 when any are missing, so it
  can be scheduled. `--days N` limits the check to recently active
  sessions (large Hermes stores are slow to read in full). Two
  adapters went blind for weeks after upstream layout changes while
  `daily` logged success; this is the check that would have shown it.

- **Subagent threads** (`[content] subagents = true`, off by default).
  Claude Code and Cowork keep each subagent's conversation in
  `<session>/subagents/agent-*.jsonl`; with the switch on, every
  thread is captured as its own session under the source
  `claude-subagent` / `cowork-subagent`, titled
  `<agent type>: <description>`, with the same structural drops and
  redaction. `search` and the MCP listing tools leave threads out
  unless that source is named; daily indexes never list them. See
  [ADR-0008](docs/adr/0008-subagent-threads-as-separate-sessions.md).

### Fixed

- **Codex `archived_sessions/` is scanned.** A session archived in
  Codex before its first capture moved out of `sessions/` and was
  never rendered.

- **`--source X` no longer rewrites daily indexes.** `daily` and
  `backfill` built each touched daily index from the records of the
  selected source alone and overwrote the file, dropping every other
  source's rows for that date. Single-source runs now write session
  files only and leave the daily index as it is.

- **Codex sessions started in the same minute overwrote each other.**
  Codex ids are UUIDv7, so the 8-char prefix used in the filename is a
  timestamp shared by every session started within ~65 s; parallel
  runs with the same title and project rendered to one file. Codex
  filenames now use the id's last 8 chars (as Hermes already does).
  Existing Codex files are re-rendered under the new name on the next
  `backfill`; remove the old-named copies afterwards.

- **Compressed Codex rollouts were invisible.** Codex compresses older
  rollouts in place to `rollout-*.jsonl.zst`; the adapter only globbed
  `.jsonl`, so a session compressed before its first capture was never
  archived. Both are read now (a `.zst` is skipped while its plain twin
  exists). Adds the `zstandard` dependency on Python < 3.14; 3.14+ uses
  the stdlib `compression.zstd`.

- **Cowork sessions newer than mid-September were not captured.** The
  desktop app now names a session directory by the first 8 hex chars
  of its id and nests some sessions under `agent/`; the adapter only
  globbed `local_*`. Both shapes are found now, and the short-named
  directory still resolves its `local_<id>.json` metadata.

## [0.4.0] — 2026-11-26

Two more agents and the missing last mile of multi-machine: archives
now actually move between hosts. See
[`docs/adr/0007-cowork-hermes-adapters-and-pull-sync.md`](docs/adr/0007-cowork-hermes-adapters-and-pull-sync.md).

### Added

- **Claude Cowork adapter** (`cowork_parser.py`, `--source cowork`).
  Reads the Claude Code transcripts the desktop app keeps per session
  under `~/Library/Application Support/Claude/local-agent-mode-sessions/`
  and reuses the Claude parser, structural drops included. Project =
  first user-selected folder, else `cowork`.
- **Hermes adapter** (`hermes_parser.py`, `--source hermes`). Reads
  `~/.hermes/state.db` and `~/.hermes/profiles/*/state.db` read-only.
  Covers every Hermes surface — CLI, TUI, desktop, web UI, chat
  gateways; sessions without a cwd are grouped as `hermes-<surface>`.
  Structural drops apply to `terminal` / `read_file` tool results,
  `search_files` credential globs, `execute_code` reading the
  environment, and `process` polls of dropped background commands.
  Filenames use the tail of the Hermes session id (the head is a date).
- **`[hermes].exclude_sources`** — Hermes session sources to skip.
  Defaults to the automated ones (cron, tool, subagent, eval, kanban,
  oneshot, webhook, api_server); `legacy-*` is always skipped.
- **`pull [HOST…]` subcommand and `[sync].hosts`** — rsync other
  machines' rendered archives over ssh, then upsert their sessions
  into the index (this machine's rows are not touched). `daily` pulls
  `[sync].hosts` after its own capture. Regular Markdown files only
  (no symlinks, local permissions), own machine subtree excluded,
  never deletes, unreachable hosts are skipped.

### Security

- **`KEY=value` is redacted anywhere on a line**, not only at line
  start — `grep` output (`.env:11:API_KEY=…`) and Markdown-wrapped
  tool results previously kept the value when it had no vendor
  prefix. Structural drops now also cover `grep` / `rg` / `head` /
  `tail` / `sed` / `awk` / `source` on credential files, not just
  `cat`. Archives rendered by earlier versions keep what they
  already contain; re-run `backfill`, and re-redact sessions whose
  sources are gone.

### Changed

- **`daily` loads Hermes by time window** rather than re-reading the
  whole store, so a multi-gigabyte `state.db` stays cheap to capture.
  JSONL adapters are unchanged.
- `ruff check .` is clean (was 21 style findings); no behaviour
  change.

### Fixed

- **One Mac no longer becomes several machines.** On macOS the
  default machine name now comes from `scutil --get LocalHostName`
  instead of `socket.gethostname()`, which follows the current
  network's DHCP/DNS (`mac.fritz.box`, `Mac`, …) and had split one
  laptop's archive across four subtrees. Explicit `[machine].name`
  still wins.
- **Codex sessions titled `<recommended_plugins> Here is a list…`.**
  Two newer Codex priming blocks (`<recommended_plugins>`,
  `<external_codex_apps_open_page>`) weren't recognized as synthetic,
  so they became the session title and first turn.
- `pyproject.toml` / `__version__` had drifted behind the changelog
  (0.2.0 / 0.1.0 while 0.3.0 was released); both now read 0.4.0.

## [0.3.0] — 2026-04-30

Multi-machine ingestion. Sessions now carry a `machine` discriminator
alongside `source`, the output layout grows a per-machine segment,
and the FTS index can be rebuilt by walking session MDs on disk —
the foundation for "one archive across MBP + Mac mini + Ubuntu, with
search that sees every machine's captures from any one of them." See
[`docs/adr/0006-multi-machine-ingestion.md`](docs/adr/0006-multi-machine-ingestion.md)
for the design.

### Added

- **`[machine]` config section** with optional `name` field. Empty →
  sanitized `socket.gethostname()` (lowercase, strip trailing
  `.local`, normalize to `[a-z0-9_-]`). Resolved once at run start
  via `state.resolve_machine_name(cfg)`.
- **`Record.machine` field** stamped onto every parsed record by the
  CLI. Both adapters (Claude Code + Codex) inherit the value.
- **`machine` column on the FTS index** (`sessions` table +
  `sessions_fts` virtual table). Composite PK is now
  `(id, date, source, machine)`. Schema migration runs on first
  v0.3.0 start; legacy v0.2.0 DBs (PK includes source but not
  machine) are rebuilt preserving rows.
- **`--machine` CLI flag** on `daily`, `backfill`, and `search`.
  Passthrough on `search`; informational no-op on ingest paths
  (only the local machine's JSONL is on this filesystem) — passing
  a non-current value logs a warning.
- **`machine` parameter on all four MCP tools**
  (`search_sessions`, `list_projects`, `list_recent_sessions`,
  `get_session_text`). Result rows expose `machine` alongside
  `source` so the LLM can post-filter or attribute hits.
- **`search --rebuild` walks the data dir's session MDs** rather
  than re-running the JSONL pipeline. New helpers
  `parse_session_md(text)` and `index_row_from_md(path)` parse
  YAML frontmatter into `SessionIndexRow`. After `git pull` brings
  in another machine's MDs, `--rebuild` indexes them — no JSONL
  needed.
- **`migrate-machine OLD NEW` subcommand** for renaming a machine
  in place across paths, frontmatter, and FTS. Useful when source
  JSONLs may have been pruned (Claude Code / Codex retention,
  manual cleanup, disk pressure) — wipe-and-rebackfill would lose
  those sessions, so we rewrite frontmatter, move the per-machine
  subtree, and update FTS rows in lockstep instead. `--dry-run`
  reports what would change. Refuses to merge if the target
  subtree already exists.
- **Three-layer architecture documented** in `docs/ARCHITECTURE.md`
  with a multi-machine sync section explaining which layers
  travel between hosts (Layer 2 only) and when to rebuild Layer 3
  (after every external change to Layer 2). Naming the layers
  (sources / MDs / FTS) makes "which layer does this feature
  operate on?" the first question for future contributors.
- **Lesson-capture process rule** added to `AGENTS.md`. After
  every turn producing a real lesson, append to
  `untracked/LESSONS.md` using the existing
  What-happened / Root-cause / Prevention structure. Cross-linked
  from `untracked/LESSONS.md`'s own header.

### Changed

- **Output layout**: `sessions/<machine>/<source>/<project>/<file>.md`
  (was `sessions/<source>/<project>/`). Per-machine subtrees never
  collide on git merge.
- **Daily index path**: `daily/<machine>/<date>.md` (was
  `daily/<date>.md`). Cross-machine "what happened on day X" comes
  via FTS; the daily MD is per-machine.
- **Daily index wiki-links** now use `../../sessions/<machine>/...`
  (one extra `../` to escape the per-machine daily subtree).
- **Session frontmatter** gains `machine: <name>` and a
  `machine/<name>` tag.
- **First v0.3.0 run migrates a v0.2.0 archive in place**
  (`state.migrate_archive_to_per_machine`): legacy
  `sessions/<source>/` and flat `daily/<date>.md` files move under
  `sessions/<this-machine>/<source>/` and
  `daily/<this-machine>/`. Idempotent; custom `output.dir` values
  receive the same treatment.
- **Default data dir renamed for symmetry**: was
  `~/.local/share/ai-sessions/`, now
  `~/.local/share/ai-session-capture/` so the data dir lines up
  with `~/.config/ai-session-capture/` and
  `~/.local/state/ai-session-capture/`. The `migrate_data_dir`
  shim chains through legacy → new in one rename: a v0.1.x or
  v0.2.0 user with `claude-sessions` / `ai-sessions` lands
  directly at `ai-session-capture` on first v0.3.x start. Custom
  `output.dir` values are left alone.
- **Search CLI text output** now reads `<date> · <machine>/<source>
  · <project> · <id>` (was `<date> · <source> · <project> · <id>`).

### Out of scope for 0.3.0

- **Auto-push to a shared remote** (BACKLOG #C) — the multi-machine
  semantics are in place but each machine's archive stays local
  until #C wires git push/pull.
- **OpenCode adapter** (BACKLOG #A) — same v0.2.0 pattern; lands as
  v0.4.0.

## [0.2.0] — 2026-04-30

Multi-source ingestion arrives: alongside the Claude Code adapter,
this release ships a **Codex adapter** for OpenAI's Codex CLI rollout
JSONL transcripts. To match the broader product framing, the binary
and Python package are renamed (was `claude-session-capture`).
See [`docs/adr/0005-multi-source-codex-adapter.md`](docs/adr/0005-multi-source-codex-adapter.md)
for the design.

### Added

- **Codex adapter** (`ai_session_capture.codex_parser`) — reads
  `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, normalizes into
  the same `Record` type used by Claude. Same redaction, render,
  search, and MCP layers — adapters share everything downstream of
  the parser.
- **`--source claude|codex|all`** CLI flag on `daily`, `backfill`,
  and `search`. Default is `all`; absent source dirs are silently
  skipped, so a Claude-only or Codex-only user sees nothing change
  by default.
- **`source` filter** on the MCP tools `search_sessions`,
  `list_projects`, `list_recent_sessions`, `get_session_text`.
- **`source` column** on the FTS index (`sessions` table +
  `sessions_fts` virtual table). Schema migration runs on first v0.2.0
  start; legacy `(id, date)`-keyed DBs are rebuilt with the new
  `(id, date, source)` PK preserving rows.

### Changed

- **Package + CLI rename:** `claude-session-capture` →
  `ai-session-capture` (Python package `claude_session_capture` →
  `ai_session_capture`). Forward-looking name for the
  multi-adapter shape that now exists in code, not just intent.
- **XDG paths rename**, with one-shot in-place migration on first
  v0.2.0 run:
  - Config: `~/.config/claude-session-capture/` →
    `~/.config/ai-session-capture/`
  - State: `~/.local/state/claude-session-capture/` →
    `~/.local/state/ai-session-capture/`
  - Data (default): `~/.local/share/claude-sessions/` →
    `~/.local/share/ai-sessions/` (only migrated when the user is
    on the default `output.dir`; custom dirs are left alone).
- **Output layout** is now `sessions/<source>/<project>/<file>.md`
  (was `sessions/<project>/<file>.md`). Project names that collide
  across sources (same `cwd` used with both agents) are
  disambiguated by the `source` segment.
- **Scheduling unit + label rename:** launchd label and systemd unit
  names are now `ai-session-capture.daily` /
  `ai-session-capture.{service,timer}`. Re-run
  `./scripts/install.sh` after upgrade.
- **MCP `mcpServers` entry:** the `command` in
  `~/.claude/settings.json` must point at `ai-session-capture`
  (one-line edit per machine).

### Fixed

- Session frontmatter now reflects the source: `source: <name>`
  field plus a `<source>-session` tag (was hardcoded
  `claude-session` for every adapter).
- Codex user records that contain only system-priming blocks
  (every `input_text` filtered as priming, no real content) are no
  longer emitted as empty `Q` turns.

### Security

- **Codex transcripts** receive the same structural-drop + regex
  redaction treatment as Claude. The shared `SENSITIVE_BASH` /
  `SENSITIVE_PATH` matchers gate Codex's `shell` calls and Codex's
  `Read`-equivalent file accesses identically.

## [0.1.0] — 2026-04-23

Initial public release of **ai-session-capture**; this release ships
the **Claude Code adapter** (`claude_session_capture` Python package).
Future Codex and OpenCode adapters will land as sibling packages —
see [`BACKLOG.md`](BACKLOG.md).

### Added

- Per-session Markdown output under `sessions/<project>/` plus a
  per-day index under `daily/` with Obsidian-style backlinks
  between the two.
- SQLite FTS5 search index with a `search` CLI subcommand (phrase,
  AND/OR/NOT, prefix queries; `--project`, `--since`, `--until`,
  `--format text|json`, `--rebuild`).
- MCP stdio server (`mcp-serve`) exposing four read-only tools:
  `search_sessions`, `list_projects`, `list_recent_sessions`,
  `get_session_text`.
- Cross-platform scheduling: `install.sh` auto-detects macOS
  (launchd) or Linux (systemd user timer); fires once daily with
  catch-up-on-wake semantics.
- TOML configuration with project aliases, granularity control
  (`session` / `session+daily`), sidechain filtering, tool-call
  display mode.
- `--projects-root PATH` CLI flag for one-off imports from archived
  transcripts.

### Security

- Aggressive redaction by default: AWS, GitHub (four PAT variants),
  Anthropic, OpenAI, Slack, Google, Stripe, JWT, SSH/PEM private
  keys, database URLs with embedded credentials, and `.env`-style
  assignments with sensitive key names. Matches replaced with
  `[REDACTED:LABEL:hash6]`.
- Structural drops at parse time for `env`, `.env` reads, and
  credential-file reads — sensitive content never leaves the
  parser.
- Content-hash idempotency, atomic writes, umask `0o077`,
  directories `0o700`, files `0o600`, `O_NOFOLLOW` on reads.
- Prompt-injection neutralization (zero-width + bidi-override chars
  stripped before rendering).
- Every user-facing surface (body, filename, frontmatter, title,
  cwd) passes through redaction before reaching disk.

### Licensing

MIT.
