"""Subagent threads: separate transcripts under ``<session>/subagents/``."""

from __future__ import annotations

import json
from pathlib import Path

from ai_session_capture.cli import main
from ai_session_capture.subagents import (
    collect_subagent_meta,
    iter_subagent_jsonls,
    parse_subagent_file,
)

from .conftest import write_jsonl
from .test_cli import _seed_session, cli_env  # noqa: F401  (fixture)

PARENT = "11111111-2222-3333-4444-555555555555"
SECRET = "AKIAIOSFODNN7EXAMPLE"


def _turn(role: str, text: str, ts: str = "2026-04-20T10:01:00.000Z") -> dict:
    return {
        "type": role, "sessionId": PARENT, "uuid": f"{role}-{ts}", "timestamp": ts,
        "isSidechain": True, "agentId": "a1b2c3d4e5f60718",
        "message": {"role": role, "content": text},
    }


def _thread(session_dir: Path, agent: str, text: str, meta: dict | None) -> Path:
    path = write_jsonl(
        session_dir / "subagents" / f"agent-{agent}.jsonl",
        [_turn("user", text), _turn("assistant", "done", "2026-04-20T10:02:00.000Z")],
    )
    if meta is not None:
        path.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return path


def test_thread_is_its_own_session(fake_projects_root):
    path = _thread(
        fake_projects_root / "-home-u--proj" / PARENT, "a1b2c3d4e5f60718", "find the bug",
        {"agentType": "Explore", "description": "Locate parser"},
    )
    assert list(iter_subagent_jsonls(fake_projects_root.resolve())) == [path.resolve()]

    recs = list(parse_subagent_file(path, fake_projects_root.resolve(), source="claude"))
    thread = f"{PARENT}.a1b2c3d4e5f60718"
    assert {r.session_id for r in recs} == {thread}
    assert {r.source for r in recs} == {"claude-subagent"}
    assert not any(r.is_sidechain for r in recs)  # else render would drop them
    assert {r.project for r in recs} == {"proj"}

    meta = collect_subagent_meta(path, fake_projects_root.resolve())
    assert meta[thread].custom_title == "Explore: Locate parser"
    assert meta[thread].first_prompt == "find the bug"


def _backfill(tmp_path: Path, enabled: bool) -> Path:
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"[content]\nsubagents = {'true' if enabled else 'false'}\n")
    assert main(["--config", str(cfg), "backfill"]) == 0
    return tmp_path / ".local" / "share" / "ai-session-capture"


def test_capture_is_off_by_default(cli_env, fake_projects_root):  # noqa: F811
    _seed_session(fake_projects_root)
    _thread(fake_projects_root / "p" / "sess1", "aaaa", "find the bug", None)
    assert main(["--config", "/nonexistent.toml", "backfill"]) == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert not any(base.rglob("sessions/*/claude-subagent"))


def test_enabled_capture_renders_thread_but_keeps_it_out_of_daily_index(
    cli_env, fake_projects_root  # noqa: F811
):
    _seed_session(fake_projects_root)
    _thread(
        fake_projects_root / "p" / "sess1", "aaaa", f"use key {SECRET}",
        {"agentType": "general-purpose", "description": f"Deploy with {SECRET}"},
    )
    base = _backfill(cli_env, enabled=True)
    mds = list(base.rglob("sessions/*/claude-subagent/p/*.md"))
    assert len(mds) == 1
    text = mds[0].read_text()
    assert "session_id: sess1.aaaa" in text
    assert "general-purpose" in text
    assert SECRET not in text and SECRET.lower() not in mds[0].name.lower()
    daily = next((base / "daily").rglob("*.md")).read_text()
    assert "claude-subagent" not in daily and "sess1"[:5] in daily


def test_cowork_thread_takes_the_parent_sessions_project(cli_env, tmp_path, monkeypatch):  # noqa: F811
    account = tmp_path / "cowork" / "org" / "acct"
    proj = account / "local_x" / ".claude" / "projects" / "-sessions-a"
    write_jsonl(proj / "cw.jsonl", [dict(_turn("user", "parent"), isSidechain=False)])
    _thread(proj / "cw", "bbbb", "sub task", None)
    (account / "local_x.json").write_text(
        json.dumps({"userSelectedFolders": ["/Users/u/Client Docs"]})
    )
    monkeypatch.setenv("COWORK_SESSIONS_ROOT", str((tmp_path / "cowork").resolve()))
    base = _backfill(cli_env, enabled=True)
    assert len(list(base.rglob("sessions/*/cowork-subagent/client-docs/*.md"))) == 1


def test_search_skips_threads_unless_their_source_is_named(cli_env, fake_projects_root):  # noqa: F811
    from ai_session_capture import search as S

    _seed_session(fake_projects_root)
    _thread(fake_projects_root / "p" / "sess1", "aaaa", "zebracorn hunt", None)
    _backfill(cli_env, enabled=True)
    assert S.search("zebracorn") == []
    assert [r.source for r in S.search("zebracorn", source="claude-subagent")] == [
        "claude-subagent"
    ]
    assert all(not r["source"].endswith("-subagent") for r in S.list_recent())
