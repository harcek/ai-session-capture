"""Hermes parser tests — SQLite mapping, structural drops, filters, webui."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from ai_session_capture.hermes_parser import (
    MAX_TOOL_RESULT_CHARS,
    collect_hermes_meta,
    collect_hermes_webui_meta,
    hermes_session_ids,
    iter_hermes_dbs,
    parse_hermes_db,
    parse_hermes_webui_sessions,
)

SECRET = "sk-live-SUPERSECRET-0123456789"
T0 = 1_780_000_000.0

FULL_SESSIONS = "id TEXT PRIMARY KEY, source TEXT, title TEXT, cwd TEXT, started_at REAL"
FULL_MESSAGES = (
    "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, "
    "tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL, reasoning TEXT, "
    "active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0, _compressed_summary INTEGER DEFAULT 0"
)
MIN_SESSIONS = "id TEXT PRIMARY KEY, source TEXT, started_at REAL"
MIN_MESSAGES = (
    "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, timestamp REAL"
)


def make_db(path: Path, sessions: list[dict], messages: list[dict], minimal=False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE sessions ({MIN_SESSIONS if minimal else FULL_SESSIONS})")
    conn.execute(f"CREATE TABLE messages ({MIN_MESSAGES if minimal else FULL_MESSAGES})")
    conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    for s in sessions:
        conn.execute(
            f"INSERT INTO sessions ({','.join(s)}) VALUES ({','.join('?' * len(s))})",
            list(s.values()),
        )
    for m in messages:
        conn.execute(
            f"INSERT INTO messages ({','.join(m)}) VALUES ({','.join('?' * len(m))})",
            list(m.values()),
        )
    conn.commit()
    conn.close()
    return path


def call(call_id, name, **args):
    return {"id": call_id, "call_id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def msg(sid, role, content, ts, **kw):
    return {"session_id": sid, "role": role, "content": content, "timestamp": ts, **kw}


def sess(sid, source="cli", **kw):
    return {"id": sid, "source": source, "started_at": T0, **kw}


def all_text(records) -> str:
    return json.dumps([r.__dict__ for r in records], default=str)


def test_basic_mapping_tool_call_and_result(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1", cwd="/home/u/myproj")], [
        msg("s1", "system", "you are hermes", T0),
        msg("s1", "user", "list files", T0 + 1),
        msg("s1", "assistant", "running ls", T0 + 2, reasoning="think",
            tool_calls=json.dumps([call("c1", "terminal", command="ls -la", timeout=5)])),
        msg("s1", "tool", "a.txt\nb.txt", T0 + 3, tool_call_id="c1", tool_name="terminal"),
        msg("s1", "assistant", "two files", T0 + 4),
        msg("s1", "user", "thanks", T0 + 5),
    ])
    recs = list(parse_hermes_db(db))
    assert [r.kind for r in recs] == ["user", "assistant", "assistant", "user"]
    assert all(r.source == "hermes" and r.project == "myproj" and r.cwd == "/home/u/myproj"
               for r in recs)
    assert len({r.uuid for r in recs}) == 4 and recs[0].uuid.startswith("s1:")
    assert recs[0].timestamp.timestamp() == T0 + 1 and recs[0].timestamp.tzinfo is not None
    a = recs[1]
    assert a.raw_type == "hermes/assistant" and a.thinking == ["think"]
    assert a.tool_calls == [{"id": "c1", "name": "terminal",
                             "input": {"command": "ls -la", "file_path": ""}, "dropped": False}]
    assert recs[3].tool_results == [{"tool_use_id": "c1", "tool_name": "terminal",
                                     "content": "a.txt\nb.txt", "is_error": False,
                                     "dropped": False}]
    assert "you are hermes" not in all_text(recs)


def test_structural_drops_env_and_ssh_key(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "show env", T0),
        msg("s1", "assistant", "", T0 + 1, tool_calls=json.dumps([
            call("c1", "terminal", command="cat .env"),
            call("c2", "read_file", path="~/.ssh/id_rsa", limit=10),
            # meta-tool wrapper must not bypass the drop
            {"id": "c3", "type": "function", "function": {"name": "tool_call", "arguments":
                json.dumps({"name": "terminal", "arguments": {"command": "printenv"}})}},
        ])),
        msg("s1", "tool", f"OPENAI_API_KEY={SECRET}", T0 + 2, tool_call_id="c1"),
        msg("s1", "tool", f"-----BEGIN KEY----- {SECRET}", T0 + 3, tool_call_id="c2"),
        msg("s1", "tool", f"TOKEN={SECRET}", T0 + 4, tool_call_id="c3"),
        msg("s1", "user", "ok", T0 + 5),
    ])
    recs = list(parse_hermes_db(db))
    assert SECRET not in all_text(recs)
    results = recs[-1].tool_results
    assert [r["dropped"] for r in results] == [True, True, True]
    assert all(r["content"] == "" for r in results)
    assert all(tc["dropped"] for tc in recs[1].tool_calls)


def test_tool_result_capped(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "assistant", "", T0,
            tool_calls=json.dumps([call("c1", "terminal", command="ls")])),
        msg("s1", "tool", "x" * (MAX_TOOL_RESULT_CHARS + 500), T0 + 1, tool_call_id="c1"),
        msg("s1", "user", "next", T0 + 2),
    ])
    (r,) = [r for r in parse_hermes_db(db) if r.kind == "user"]
    assert len(r.tool_results[0]["content"]) == MAX_TOOL_RESULT_CHARS


def test_excluded_sources_and_legacy_prefix(tmp_path):
    db = make_db(tmp_path / "state.db",
                 [sess("keep", "webui"), sess("c", "cron"), sess("t", "tool"),
                  sess("l", "legacy-telegram")],
                 [msg(s, "user", f"hi {s}", T0) for s in ("keep", "c", "t", "l")])
    assert {r.session_id for r in parse_hermes_db(db)} == {"keep"}
    custom = {r.session_id for r in parse_hermes_db(db, exclude_sources=frozenset({"webui"}))}
    assert custom == {"c", "t"}  # legacy- is always excluded


def test_time_window_selects_whole_session(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "day one", T0),
        msg("s1", "assistant", "reply one", T0 + 10),
        msg("s1", "user", "day two", T0 + 86_400),
    ])
    inside = list(parse_hermes_db(db, since=T0 + 86_000, until=T0 + 90_000))
    assert [r.content for r in inside] == ["day one", "reply one", "day two"]
    assert list(parse_hermes_db(db, since=T0 + 100, until=T0 + 200)) == []
    # half-open: until is exclusive
    assert list(parse_hermes_db(db, since=T0 - 10, until=T0)) == []
    assert len(list(parse_hermes_db(db, until=T0 + 1))) == 3


def test_profile_discovery_and_project_naming(tmp_path):
    home = tmp_path / "hermes"
    make_db(home / "state.db", [sess("m", "tui")], [msg("m", "user", "a", T0)])
    for name in ("zeta", "alpha"):
        make_db(home / "profiles" / name / "state.db", [sess(name, "tui")],
                [msg(name, "user", "b", T0)])
    (home / "profiles" / "empty").mkdir()
    dbs = list(iter_hermes_dbs(home))
    assert [p.relative_to(home).as_posix() for p in dbs] == [
        "state.db", "profiles/alpha/state.db", "profiles/zeta/state.db"]
    projects = [next(parse_hermes_db(p)).project for p in dbs]
    assert projects == ["hermes-tui", "hermes-alpha", "hermes-zeta"]


def test_hermes_home_env(tmp_path, monkeypatch):
    make_db(tmp_path / "state.db", [], [])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert list(iter_hermes_dbs()) == [tmp_path / "state.db"]


def test_minimal_schema_still_parses(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1", "desktop")],
                 [msg("s1", "user", "old hermes", T0), msg("s1", "assistant", "yes", T0 + 1)],
                 minimal=True)
    recs = list(parse_hermes_db(db))
    assert [r.content for r in recs] == ["old hermes", "yes"]
    assert recs[0].project == "hermes-desktop"
    assert collect_hermes_meta(db)["s1"].first_prompt == "old hermes"


def test_compaction_rewind_and_summary_rows(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "original q", T0, active=0, compacted=1),
        msg("s1", "assistant", "original a", T0 + 1, active=0, compacted=1),
        msg("s1", "user", "rewound q", T0 + 2, active=0, compacted=0),
        msg("s1", "user", "summary of earlier", T0 + 3, active=1, _compressed_summary=1),
        msg("s1", "user", "[CONTEXT COMPACTION] legacy summary", T0 + 3),
        # carried-forward clone of the compacted tail
        msg("s1", "assistant", "original a", T0 + 1, active=1),
        msg("s1", "user", "new q", T0 + 5, active=1),
    ])
    assert [r.content for r in parse_hermes_db(db)] == ["original q", "original a", "new q"]


def test_repeated_user_turn_after_compaction_is_kept(tmp_path):
    """Clones keep their timestamp; a user typing the same word again doesn't."""
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "continue", T0, active=0, compacted=1),
        msg("s1", "assistant", "done", T0 + 1, active=0, compacted=1),
        msg("s1", "user", "continue", T0 + 900, active=1),
    ])
    assert [r.content for r in parse_hermes_db(db)] == ["continue", "done", "continue"]


def test_structural_drops_follow_up_and_sibling_tools(tmp_path):
    """Secrets reached without a sensitive command on the *same* call."""
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "go", T0),
        msg("s1", "assistant", "", T0 + 1, tool_calls=json.dumps([
            call("c1", "terminal", command="env", background=True),
            call("c2", "process", action="poll", session_id="proc_1"),
            call("c3", "search_files", pattern="KEY", path="~/.hermes", file_glob=".env*"),
            call("c4", "execute_code", code="import os; print(dict(os.environ))"),
        ])),
        msg("s1", "tool", "started proc_1", T0 + 2, tool_call_id="c1"),
        msg("s1", "tool", f"OPENAI_API_KEY={SECRET}", T0 + 3, tool_call_id="c2"),
        msg("s1", "tool", f".env:1:KEY={SECRET}", T0 + 4, tool_call_id="c3"),
        msg("s1", "tool", f"{{'KEY': '{SECRET}'}}", T0 + 5, tool_call_id="c4"),
        msg("s1", "user", "ok", T0 + 6),
    ])
    recs = list(parse_hermes_db(db))
    assert SECRET not in all_text(recs)
    assert [r["dropped"] for r in recs[-1].tool_results] == [True] * 4


def test_process_poll_kept_when_nothing_was_dropped(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [
        msg("s1", "user", "go", T0),
        msg("s1", "assistant", "", T0 + 1, tool_calls=json.dumps([
            call("c1", "process", action="poll", session_id="proc_1"),
        ])),
        msg("s1", "tool", "build finished", T0 + 2, tool_call_id="c1"),
        msg("s1", "user", "ok", T0 + 3),
    ])
    assert list(parse_hermes_db(db))[-1].tool_results[0]["content"] == "build finished"


def test_db_bytes_unchanged(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1")], [msg("s1", "user", "hi", T0)])
    before = db.read_bytes()
    list(parse_hermes_db(db))
    collect_hermes_meta(db)
    hermes_session_ids(db)
    assert db.read_bytes() == before
    assert not (tmp_path / "state.db-journal").exists()


def test_meta_title_and_first_prompt(tmp_path):
    db = make_db(tmp_path / "state.db", [sess("s1", title="My Title"), sess("s2"),
                                         sess("cr", "cron")], [
        msg("s1", "user", "", T0),
        msg("s1", "user", "real prompt", T0 + 1),
        msg("s2", "user", "s2 prompt", T0),
        msg("cr", "user", "cron prompt", T0),
    ])
    meta = collect_hermes_meta(db)
    assert set(meta) == {"s1", "s2"}
    assert meta["s1"].custom_title == "My Title" and meta["s1"].first_prompt == "real prompt"
    assert meta["s2"].custom_title is None and meta["s2"].first_prompt == "s2 prompt"


def write_webui(home: Path, name: str, data) -> None:
    d = home / "webui" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(data))
    os.chmod(p, 0o600)


def test_webui_fallback_with_skip_ids_and_drops(tmp_path):
    home = tmp_path / "hermes"
    db = make_db(home / "state.db", [sess("indb", "webui")], [msg("indb", "user", "x", T0)])
    ws = tmp_path / "workspace" / "webproj"
    ws.mkdir(parents=True)
    write_webui(home, "indb.json", {"session_id": "indb", "messages": [
        {"role": "user", "content": "dup", "timestamp": T0}]})
    write_webui(home, "only.json", {
        "session_id": "only", "title": "Web Title", "workspace": str(ws),
        "created_at": T0, "updated_at": T0 + 9, "messages": [
            {"role": "user", "content": "web prompt", "timestamp": T0},
            {"role": "assistant", "content": "", "timestamp": T0 + 1,
             "tool_calls": [call("w1", "terminal", command="env")]},
            {"role": "tool", "content": [{"type": "text", "text": f"K={SECRET}"}],
             "tool_call_id": "w1", "timestamp": T0 + 2},
            {"role": "user", "content": "after", "timestamp": None},
        ]})
    write_webui(home, "noworkspace.json", {"session_id": "nows", "workspace": "/nope/missing",
                                           "messages": [{"role": "user", "content": "q"}]})
    write_webui(home, "_index.json", [{"session_id": "only"}])

    skip = hermes_session_ids(db)
    recs = list(parse_hermes_webui_sessions(home, skip_ids=skip))
    assert {r.session_id for r in recs} == {"only", "nows"}
    assert SECRET not in all_text(recs)
    only = [r for r in recs if r.session_id == "only"]
    assert only[0].project == "webproj"
    assert only[-1].tool_results[0]["dropped"] is True
    assert only[-1].timestamp.timestamp() == T0 + 2  # missing ts: previous row's
    assert [r.project for r in recs if r.session_id == "nows"] == ["hermes-webui"]
    assert len({r.uuid for r in recs}) == len(recs)

    assert "indb" in {r.session_id for r in parse_hermes_webui_sessions(home)}

    in_window = {r.session_id for r in parse_hermes_webui_sessions(
        home, skip_ids=skip, since=T0 + 5, until=T0 + 10)}
    assert in_window == {"only"}  # via updated_at; nows has no timestamps

    meta = collect_hermes_webui_meta(home, skip_ids=skip)
    assert meta["only"].custom_title == "Web Title"
    assert meta["only"].first_prompt == "web prompt"
