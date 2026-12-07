"""Claude Cowork adapter — desktop-app "local agent mode" sessions.

Cowork runs a private Claude Code inside each session directory, so the
transcript is an ordinary Claude Code JSONL — just not under
``~/.claude/projects``::

    <root>/<org>/<account>/local_<id>.json                      session metadata
    <root>/<org>/<account>/local_<id>/.claude/projects/*/*.jsonl  transcript

Newer app builds name the session directory by the first 8 hex chars of
the id (metadata keeps the full ``local_<id>.json`` name) and nest some
sessions one level deeper (``agent/local_ditto_<id>/``); both are found.

That means the whole Claude parser (including its structural drops) is
reused verbatim; this module only finds the files and relabels the
records with ``source="cowork"`` and a project taken from the metadata.
The sibling ``audit.jsonl`` carries the same turns in SDK stream format
and is ignored.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path

from .parser import Record, SessionMeta, collect_session_meta, parse_file
from .subagents import GLOB as SUBAGENT_GLOB

logger = logging.getLogger("csc")

FALLBACK_PROJECT = "cowork"


def default_cowork_root() -> Path:
    """``$COWORK_SESSIONS_ROOT`` (test/dev hook) or the macOS desktop-app path.

    Cowork has no Linux build; on other platforms the directory simply
    doesn't exist and the adapter contributes nothing.
    """
    env_root = os.environ.get("COWORK_SESSIONS_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(
        "~/Library/Application Support/Claude/local-agent-mode-sessions"
    ).expanduser().resolve()


def iter_cowork_jsonls(root: Path | None = None) -> Iterator[Path]:
    """Yield every Cowork session transcript under ``root``."""
    root = root or default_cowork_root()
    if not root.exists():
        return
    yield from _glob(root, "*.jsonl")


def iter_cowork_subagent_jsonls(root: Path | None = None) -> Iterator[Path]:
    """Yield every subagent thread transcript (see ``subagents.py``)."""
    root = root or default_cowork_root()
    if not root.exists():
        return
    yield from _glob(root, SUBAGENT_GLOB)


def cowork_subagent_project(jsonl: Path) -> str:
    """Project of the Cowork session that owns a subagent transcript."""
    # local_<id>/.claude/projects/<proj>/<session>/subagents/<f>.jsonl
    return _project(_session_info(jsonl.parents[5]))


def _glob(root: Path, leaf: str) -> list[Path]:
    tail = f".claude/projects/*/{leaf}"
    return sorted([*root.glob(f"*/*/*/{tail}"), *root.glob(f"*/*/*/*/{tail}")])


def _session_info(session_dir: Path) -> dict:
    """Load ``local_<id>.json`` for a Cowork session directory.

    Missing or malformed metadata is normal (archived / in-flight
    sessions) and yields ``{}`` — the transcript is still captured.
    """
    info = session_dir.with_suffix(".json")
    if not info.exists():  # short dir name: <id[:8]>/ beside local_<id>.json
        info = next(session_dir.parent.glob(f"local_{session_dir.name}-*.json"), info)
    try:
        fd = os.open(info, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _project(info: dict) -> str:
    """First user-selected folder's name, else a fixed ``cowork`` bucket.

    The session's real cwd is a sandbox path with a random codename
    (``/sessions/zen-focused-cerf``), useless for grouping.
    """
    folders = info.get("userSelectedFolders")
    if isinstance(folders, list) and folders and isinstance(folders[0], str):
        return Path(folders[0]).name or FALLBACK_PROJECT
    return FALLBACK_PROJECT


def parse_cowork_file(path: Path, root: Path | None = None) -> Iterator[Record]:
    """Yield Records from one Cowork transcript, relabelled for this source."""
    root = root or default_cowork_root()
    project = _project(_session_info(path.parents[3]))
    for rec in parse_file(path, root=root):
        rec.source = "cowork"
        rec.project = project
        yield rec


def collect_cowork_meta(
    path: Path, root: Path | None = None
) -> dict[str, SessionMeta]:
    """Claude-style meta scan, with the Cowork session title as fallback title."""
    root = root or default_cowork_root()
    out = collect_session_meta(path, root=root)
    title = _session_info(path.parents[3]).get("title")
    if isinstance(title, str) and title:
        for meta in out.values():
            if not meta.custom_title:
                meta.custom_title = title
    return out
