"""Read Hermes Agent sessions into normalized records.

Hermes keeps transcripts in a live SQLite DB (``<home>/state.db``, plus
``<home>/profiles/<name>/state.db`` per named profile), not JSONL. We
open it strictly read-only and filter in SQL because a single DB can be
many GB. The third-party hermes-webui additionally keeps its own JSON
session files under ``<home>/webui/sessions/``; some of those never
reach state.db, so they are read as a fallback.

Same security posture as the Claude and Codex parsers: tool results of
sensitive shell commands / credential-file reads are blanked here, at
parse time, before anything downstream sees them.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from .codex_parser import _project_from_cwd
from .parser import (
    Record,
    SessionMeta,
    assert_under_root,
    is_sensitive_bash,
    is_sensitive_path,
)

logger = logging.getLogger("csc")

DEFAULT_EXCLUDED_SOURCES: frozenset[str] = frozenset({
    "cron", "tool", "subagent", "eval", "kanban", "oneshot", "webhook", "api_server",
})

# ponytail: per-result ceiling at parse time; the renderer truncates further.
MAX_TOOL_RESULT_CHARS = 20_000
# ponytail: webui JSON files are loaded whole; skip anything larger.
MAX_WEBUI_FILE_BYTES = 64 * 1024 * 1024

# Hermes-injected rows rendered by its own UI as notices, not as turns.
_SYNTHETIC_DISPLAY_KINDS = frozenset({
    "hidden", "internal_notification", "async_delegation_complete",
    "process_complete", "model_switch",
})
_COMPACTION_PREFIX = "[CONTEXT COMPACTION"
_CMD_KEYS = ("command", "cmd", "code")  # terminal / execute_code
# read_file, search_files (``file_glob=".env*"`` reads the same files), skill_view
_PATH_KEYS = ("path", "file_path", "filename", "file_glob")
# execute_code / ``python -c`` reaching the environment without a shell ``env``.
_ENV_IN_CODE = re.compile(r"os\.environ|getenv|dotenv")
# Follow-up tools whose result is the output of an *earlier* call.
_FOLLOW_UP_TOOLS = frozenset({"process"})


def default_hermes_home() -> Path:
    """``$HERMES_HOME`` else ``~/.hermes``."""
    return Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()


def iter_hermes_dbs(home: Path | None = None) -> Iterator[Path]:
    """Existing ``state.db`` files: main first, then profiles sorted by name."""
    home = home or default_hermes_home()
    main = home / "state.db"
    if main.is_file():
        yield main
    yield from sorted(p for p in home.glob("profiles/*/state.db") if p.is_file())


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(Path(db_path).resolve()))}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _profile_of(db_path: Path) -> str:
    p = Path(db_path)
    return p.parent.name if p.parent.parent.name == "profiles" else ""


def _project(cwd: str, profile: str, source: str) -> str:
    return _project_from_cwd(cwd) or f"hermes-{profile or source or 'unknown'}"


def _ts(epoch) -> datetime | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _in_window(epoch, since: float | None, until: float | None) -> bool:
    if epoch is None:
        return False
    return (since is None or epoch >= since) and (until is None or epoch < until)


def _text(content) -> str:
    """Rows hold a string; webui tool results may be a list of blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        )
    return str(content)


def _scan_args(obj, cmds: list[str], paths: list[str]) -> None:
    """Collect every command-ish / path-ish string, recursing into nested
    args so the ``tool_call`` meta-tool (``{"name", "arguments"}`` or
    ``{"calls": [...]}``) can't smuggle a sensitive call past the drop."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                if k in _CMD_KEYS:
                    cmds.append(v)
                elif k in _PATH_KEYS:
                    paths.append(v.rstrip("*"))  # glob ``.env*`` → ``.env``
                elif k == "arguments":
                    with contextlib.suppress(json.JSONDecodeError):
                        _scan_args(json.loads(v), cmds, paths)
            else:
                _scan_args(v, cmds, paths)
    elif isinstance(obj, list):
        for v in obj:
            _scan_args(v, cmds, paths)


def _parse_tool_calls(raw) -> list[tuple[str, str, str, str, bool]]:
    """``tool_calls`` JSON → ``[(call_id, name, command, file_path, drop)]``."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            return []
    out = []
    for tc in raw if isinstance(raw, list) else []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args else {}
            except json.JSONDecodeError:
                args = {}
        cmds: list[str] = []
        paths: list[str] = []
        _scan_args(args, cmds, paths)
        drop = any(
            is_sensitive_bash(c) or _ENV_IN_CODE.search(c) for c in cmds
        ) or any(is_sensitive_path(p) for p in paths)
        call_id = tc.get("id") or tc.get("call_id") or ""
        out.append((
            call_id, fn.get("name") or "?",
            cmds[0] if cmds else "", paths[0] if paths else "", drop,
        ))
    return out


def _records(
    rows: Iterable[dict], session_id: str, cwd: str, project: str, fallback_ts
) -> Iterator[Record]:
    """Shared row → Record mapping for DB rows and webui JSON messages.

    Tool-role rows queue up and attach to the next user record's
    ``tool_results`` (the renderer shows results on user turns), same as
    ``codex_parser``. Results with no following user turn are dropped.
    """
    tool_name_by_id: dict[str, str] = {}
    dropped_ids: set[str] = set()
    pending: list[dict] = []
    last_ts = _ts(fallback_ts)

    for n, row in enumerate(rows):
        role = row.get("role")
        content = _text(row.get("content"))
        if role in ("user", "assistant") and content.startswith(_COMPACTION_PREFIX):
            continue  # unflagged legacy compression summary
        ts = _ts(row.get("timestamp")) or last_ts
        last_ts = ts
        mid = row.get("id")
        uuid = f"{session_id}:{mid:08d}" if isinstance(mid, int) else f"{session_id}:w{n:08d}"

        if role == "tool":
            call_id = row.get("tool_call_id") or ""
            if call_id not in tool_name_by_id:
                # Orphan result: no registered call to judge it by, so it
                # can't be cleared as non-sensitive. Skip, like Codex.
                logger.debug("hermes parser: orphan tool result in %s", session_id)
                continue
            # ponytail: a ``process`` poll returns a background command's
            # output; once any call in the session was dropped we blank all
            # of them rather than track which background id belongs to which.
            dropped = call_id in dropped_ids or (
                bool(dropped_ids) and tool_name_by_id[call_id] in _FOLLOW_UP_TOOLS
            )
            pending.append({
                "tool_use_id": call_id,
                "tool_name": tool_name_by_id[call_id],
                "content": "" if dropped else content[:MAX_TOOL_RESULT_CHARS],
                "is_error": False,
                "dropped": dropped,
            })
            continue

        if role == "assistant":
            calls = []
            for call_id, name, cmd, fp, drop in _parse_tool_calls(row.get("tool_calls")):
                tool_name_by_id[call_id] = name
                if drop:
                    dropped_ids.add(call_id)
                calls.append({
                    "id": call_id,
                    "name": name,
                    "input": {"command": cmd, "file_path": fp} if (cmd or fp) else {},
                    "dropped": drop,
                })
            reasoning = row.get("reasoning") or row.get("reasoning_content") or ""
            if not content and not calls and not reasoning:
                continue
            yield Record(
                session_id=session_id, timestamp=ts, kind="assistant",
                content=content, uuid=uuid, cwd=cwd, project=project,
                tool_calls=calls,
                thinking=[reasoning] if isinstance(reasoning, str) and reasoning else [],
                raw_type="hermes/assistant", source="hermes",
            )
        elif role == "user":
            if not content and not pending:
                continue
            yield Record(
                session_id=session_id, timestamp=ts, kind="user",
                content=content, uuid=uuid, cwd=cwd, project=project,
                tool_results=pending, raw_type="hermes/user", source="hermes",
            )
            pending = []
        # system and unknown roles: skipped

    if pending:
        logger.debug(
            "hermes parser: %d unattached tool result(s) at end of %s",
            len(pending), session_id,
        )


def _select_sessions(conn, since, until, exclude_sources) -> list[tuple]:
    """``[(id, source, cwd, title, started_at)]`` passing source + window filters.

    The source filter runs on the ``(source, id)`` covering index and the
    window on an ``EXISTS`` against ``(session_id, timestamp)``, so neither
    touches the (large) session rows of excluded sessions.
    """
    cols = _columns(conn, "sessions")
    cwd = "cwd" if "cwd" in cols else "NULL"
    title = "title" if "title" in cols else "NULL"
    excl = sorted(exclude_sources)
    where = [
        f"COALESCE(source, '') NOT IN ({','.join('?' * len(excl))})" if excl else "1",
        "COALESCE(source, '') NOT LIKE 'legacy-%'",
    ]
    params: list = list(excl)
    if since is not None or until is not None:
        cond = ["m.session_id = s.id"]
        if since is not None:
            cond.append("m.timestamp >= ?")
            params.append(since)
        if until is not None:
            cond.append("m.timestamp < ?")
            params.append(until)
        where.append(f"EXISTS (SELECT 1 FROM messages m WHERE {' AND '.join(cond)})")
    sql = (
        f"SELECT id, COALESCE(source, ''), {cwd}, {title}, started_at "
        f"FROM sessions s WHERE {' AND '.join(where)} ORDER BY started_at, id"
    )
    return conn.execute(sql, params).fetchall()


def _iter_rows(conn, session_id: str, cols: set[str]) -> Iterator[dict]:
    """Transcript rows of one session, in insertion (id) order.

    Transcript = ``active=1 OR compacted=1``: compaction soft-archives
    rows as ``compacted=1`` (still history), rewind leaves ``active=0,
    compacted=0`` (discarded), ``_compressed_summary=1`` is the synthetic
    summary. Compaction may re-insert its protected tail as live clones of
    compacted rows; each active row byte-identical to an earlier compacted
    row is skipped once, so carried-forward turns appear a single time.
    Clones keep the original timestamp, which is what tells them apart
    from a user genuinely typing "continue" again.
    """
    opt = [c for c in ("tool_call_id", "tool_calls", "reasoning", "reasoning_content",
                       "active", "compacted", "display_kind") if c in cols]
    where = ["session_id = ?", "role IN ('user', 'assistant', 'tool')"]
    if "active" in cols:
        where.append("(active = 1 OR compacted = 1)" if "compacted" in cols else "active = 1")
    if "_compressed_summary" in cols:
        where.append("COALESCE(_compressed_summary, 0) = 0")
    sql = (
        f"SELECT {', '.join(['id', 'role', 'content', 'timestamp', *opt])} "
        f"FROM messages WHERE {' AND '.join(where)} ORDER BY id"
    )
    archived: Counter = Counter()
    cur = conn.execute(sql, (session_id,))
    names = [d[0] for d in cur.description]
    for values in cur:
        row = dict(zip(names, values, strict=True))
        if row.get("display_kind") in _SYNTHETIC_DISPLAY_KINDS:
            continue
        key = (row["role"], row["content"], row["timestamp"],
               row.get("tool_call_id"), row.get("tool_calls"))
        if row.get("compacted") == 1:
            archived[key] += 1
        elif archived[key]:
            archived[key] -= 1
            continue
        yield row


def parse_hermes_db(
    db_path: Path,
    *,
    since: float | None = None,
    until: float | None = None,
    exclude_sources: frozenset[str] = DEFAULT_EXCLUDED_SOURCES,
) -> Iterator[Record]:
    """Yield Records for every selected session of one Hermes DB.

    With ``since``/``until`` (epoch seconds, half-open), a session is
    selected when any message falls in the window, and then *all* its
    messages are yielded. ``sqlite3.Error`` propagates.
    """
    profile = _profile_of(db_path)
    conn = _connect_ro(db_path)
    try:
        cols = _columns(conn, "messages")
        for sid, source, cwd, _title, started in _select_sessions(
            conn, since, until, exclude_sources
        ):
            cwd = cwd or ""
            yield from _records(
                _iter_rows(conn, sid, cols), sid, cwd,
                _project(cwd, profile, source), started,
            )
    finally:
        conn.close()


def _meta(session_id: str, title, records: Iterable[Record]) -> SessionMeta:
    first = next(
        (r.content for r in records if r.kind == "user" and r.content.strip()), None
    )
    return SessionMeta(session_id=session_id, custom_title=title or None, first_prompt=first)


def collect_hermes_meta(
    db_path: Path,
    *,
    since: float | None = None,
    until: float | None = None,
    exclude_sources: frozenset[str] = DEFAULT_EXCLUDED_SOURCES,
) -> dict[str, SessionMeta]:
    """Title + first substantive user prompt per selected session."""
    out: dict[str, SessionMeta] = {}
    conn = _connect_ro(db_path)
    try:
        cols = _columns(conn, "messages")
        for sid, _source, _cwd, title, started in _select_sessions(
            conn, since, until, exclude_sources
        ):
            rows = _iter_rows(conn, sid, cols)
            out[sid] = _meta(sid, title, _records(rows, sid, "", "", started))
    finally:
        conn.close()
    return out


def hermes_session_ids(db_path: Path) -> frozenset[str]:
    """Every session id in a DB, unfiltered — the ``skip_ids`` for webui."""
    conn = _connect_ro(db_path)
    try:
        return frozenset(r[0] for r in conn.execute("SELECT id FROM sessions"))
    finally:
        conn.close()


# --- hermes-webui JSON fallback -------------------------------------------


def _iter_webui_sessions(home, skip_ids, since, until) -> Iterator[dict]:
    root = (home or default_hermes_home()) / "webui" / "sessions"
    if not root.is_dir():
        return
    root = root.resolve()
    for path in sorted(root.glob("*.json")):
        if path.name.startswith(("_", ".")):
            continue  # _index.json, drafts
        resolved = assert_under_root(path, root)
        if resolved.stat().st_size > MAX_WEBUI_FILE_BYTES:
            logger.debug("hermes parser: skipping oversized webui file %s", path)
            continue
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            try:
                d = json.load(f)
            except json.JSONDecodeError:
                continue
        if not isinstance(d, dict) or not isinstance(d.get("messages"), list):
            continue
        sid = d.get("session_id")
        if not isinstance(sid, str) or not sid or sid in skip_ids:
            continue
        msgs = [m for m in d["messages"] if isinstance(m, dict)]
        if since is not None or until is not None:
            stamps = [m.get("timestamp") for m in msgs] + [d.get("created_at"), d.get("updated_at")]
            if not any(_in_window(t, since, until) for t in stamps if isinstance(t, (int, float))):
                continue
        d["messages"] = msgs
        yield d


def _webui_records(d: dict) -> Iterator[Record]:
    ws = d.get("workspace")
    cwd = ws if isinstance(ws, str) and ws and Path(ws).expanduser().is_dir() else ""
    return _records(d["messages"], d["session_id"], cwd, _project(cwd, "webui", ""),
                    d.get("created_at"))


def parse_hermes_webui_sessions(
    home: Path | None = None,
    *,
    skip_ids: frozenset[str] = frozenset(),
    since: float | None = None,
    until: float | None = None,
) -> Iterator[Record]:
    """Records from hermes-webui JSON sessions whose id isn't in ``skip_ids``
    (pass the union of ``hermes_session_ids`` over all DBs)."""
    for d in _iter_webui_sessions(home, skip_ids, since, until):
        yield from _webui_records(d)


def collect_hermes_webui_meta(
    home: Path | None = None,
    *,
    skip_ids: frozenset[str] = frozenset(),
    since: float | None = None,
    until: float | None = None,
) -> dict[str, SessionMeta]:
    return {
        d["session_id"]: _meta(d["session_id"], d.get("title"), _webui_records(d))
        for d in _iter_webui_sessions(home, skip_ids, since, until)
    }
