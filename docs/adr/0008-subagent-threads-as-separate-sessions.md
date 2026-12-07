# ADR-0008: Subagent threads are separate, opt-in sessions

- Status: Accepted
- Date: 2026-12-07
- Builds on [ADR-0005](0005-multi-source-codex-adapter.md) (the
  `<source>/` partition).

## Context

Claude Code (and therefore Cowork) writes each subagent's conversation
to its own file, `<project>/<session-id>/subagents/agent-<id>.jsonl`,
one level below the adapters' glob. Nothing captured them. On one
laptop that was ~650 threads and ~570 MB of raw transcript — several
times the volume of the main sessions that spawned them.

The lines carry the parent's `sessionId` and `isSidechain: true`.
Fed through the existing pipeline unchanged they would merge into the
parent session, where `content.sidechain` (default `summary`) drops
them, or (`full`) interleaves dozens of threads into one file by
timestamp.

Two things are wanted independently: whether to capture threads at
all, and whether an analysis includes them.

## Decision

1. **A thread is a session of its own.** Its id is
   `<parent-session-id>.<agent-id>`; its records are relabelled with
   that id and `is_sidechain = False`. Title is
   `<agent type>: <description>` from the sibling `.meta.json`.
2. **Its source is `<source>-subagent`** (`claude-subagent`,
   `cowork-subagent`). That puts threads in their own directory,
   `sessions/<machine>/<source>-subagent/<project>/`, and their own
   index partition, with no new column or frontmatter field.
3. **Capture is opt-in:** `[content] subagents = true`. Off by
   default, the files are not read.
4. **Analysis is opt-in:** `search`, `list_recent` and `list_projects`
   skip `*-subagent` sources unless that source is named. Daily
   indexes never list threads.

## Rationale

- Separation by source reuses the partition that already exists for
  "wipe or rebuild one source independently", and makes exclusion a
  path filter for anything reading the Markdown directly.
- Reusing `content.sidechain` for the capture switch would have
  changed the meaning of `full` for inline sidechain records, which
  older transcripts still contain.
- The id names the parent, so a thread can be traced back without a
  schema change.

## Consequences

- Filenames for these sources use the id's tail; the head is the
  parent's id and identical for all siblings.
- Hermes has its own notion of subagent sessions (`source =
  "subagent"` in `state.db`), excluded by `[hermes] exclude_sources`.
  This ADR does not change that.
- Codex subagent rollouts already share the parent thread's id and
  render into the parent session; also unchanged.
