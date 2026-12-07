"""Subagent threads — transcripts Claude Code keeps beside a session.

A session that spawns subagents writes each one's conversation to its
own file, one level below the main transcript::

    <project>/<session-id>.jsonl                          main transcript
    <project>/<session-id>/subagents/agent-<id>.jsonl      one thread
    <project>/<session-id>/subagents/agent-<id>.meta.json  type + description

The lines are ordinary Claude Code records (carrying the *parent's*
``sessionId`` and ``isSidechain: true``), so the Claude parser and its
structural drops are reused verbatim. This module finds the files and
relabels each thread as a session of its own, under the source
``<source>-subagent``, so threads sit in their own directory and can
be left out of search and analysis. Cowork sessions embed the same
layout; ``cowork_parser`` supplies the paths and the project.

Opt-in: only read when ``[content] subagents = true``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from .parser import (
    Record,
    SessionMeta,
    _derive_project,
    collect_session_meta,
    default_projects_root,
    parse_file,
)

SUFFIX = "-subagent"
GLOB = "*/subagents/agent-*.jsonl"  # relative to a project directory


def is_subagent_source(source: str) -> bool:
    return source.endswith(SUFFIX)


def iter_subagent_jsonls(root: Path | None = None) -> Iterator[Path]:
    """Yield every subagent transcript under the Claude projects root."""
    root = root or default_projects_root()
    if not root.exists():
        return
    yield from sorted(root.glob(f"*/{GLOB}"))


def thread_id(path: Path) -> str:
    """``<parent-session-id>.<agent-id>`` — unique, and names the parent."""
    return f"{path.parents[1].name}.{path.stem.removeprefix('agent-')}"


def parse_subagent_file(
    path: Path, root: Path, *, source: str, project: str | None = None
) -> Iterator[Record]:
    """Yield one thread's Records, relabelled as a standalone session."""
    tid = thread_id(path)
    project = project or _derive_project(path.parents[1])
    for rec in parse_file(path, root=root):
        rec.session_id = tid
        rec.source = source + SUFFIX
        rec.project = project
        rec.is_sidechain = False  # it is the main line of its own session
        yield rec


def _thread_info(path: Path) -> dict:
    try:
        fd = os.open(path.with_suffix(".meta.json"), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def collect_subagent_meta(path: Path, root: Path) -> dict[str, SessionMeta]:
    """Title ``<agent type>: <description>``; first prompt as the fallback."""
    info = _thread_info(path)
    title = ": ".join(
        v for v in (info.get("agentType"), info.get("description"))
        if isinstance(v, str) and v
    )
    prompts = (m.first_prompt for m in collect_session_meta(path, root=root).values())
    tid = thread_id(path)
    return {
        tid: SessionMeta(
            session_id=tid,
            custom_title=title or None,
            first_prompt=next((p for p in prompts if p), None),
        )
    }
