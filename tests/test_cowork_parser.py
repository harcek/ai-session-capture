"""Cowork adapter: Claude-format transcripts in the desktop-app session tree."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_session_capture.cowork_parser import (
    collect_cowork_meta,
    iter_cowork_jsonls,
    parse_cowork_file,
)

from .conftest import write_jsonl

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def cowork_root(tmp_path, monkeypatch):
    root = tmp_path / "local-agent-mode-sessions"
    root.mkdir()
    monkeypatch.setenv("COWORK_SESSIONS_ROOT", str(root.resolve()))
    return root.resolve()


def _session(root: Path, name: str, messages: list[dict], info: dict | None) -> Path:
    account = root / "org-1" / "acct-1"
    jsonl = write_jsonl(
        account / name / ".claude" / "projects" / "-sessions-zen-cerf" / f"{SID}.jsonl",
        messages,
    )
    if info is not None:
        (account / f"{name}.json").write_text(json.dumps(info), encoding="utf-8")
    return jsonl


def _turn(role: str, content, ts: str = "2026-05-21T06:05:12.537Z") -> dict:
    return {
        "type": role,
        "sessionId": SID,
        "uuid": f"u-{role}-{ts}",
        "timestamp": ts,
        "cwd": "/sessions/zen-cerf",
        "message": {"role": role, "content": content},
    }


def test_records_are_relabelled_with_source_and_project(cowork_root):
    jsonl = _session(
        cowork_root, "local_a",
        [_turn("user", "hello"), _turn("assistant", [{"type": "text", "text": "hi"}])],
        {"userSelectedFolders": ["/Users/x/claude-cowork/Client Docs"], "title": "T"},
    )
    assert list(iter_cowork_jsonls(cowork_root)) == [jsonl]
    recs = list(parse_cowork_file(jsonl, root=cowork_root))
    assert [r.kind for r in recs] == ["user", "assistant"]
    assert {r.source for r in recs} == {"cowork"}
    assert {r.project for r in recs} == {"Client Docs"}
    assert {r.session_id for r in recs} == {SID}


def test_missing_metadata_falls_back_to_cowork_project(cowork_root):
    jsonl = _session(cowork_root, "local_b", [_turn("user", "hello")], None)
    recs = list(parse_cowork_file(jsonl, root=cowork_root))
    assert recs[0].project == "cowork"
    assert collect_cowork_meta(jsonl, root=cowork_root)[SID].first_prompt == "hello"


def test_malformed_metadata_does_not_lose_the_transcript(cowork_root):
    jsonl = _session(cowork_root, "local_c", [_turn("user", "hello")], None)
    jsonl.parents[3].with_suffix(".json").write_text("{not json", encoding="utf-8")
    assert [r.project for r in parse_cowork_file(jsonl, root=cowork_root)] == ["cowork"]


def test_structural_drop_still_applies(cowork_root):
    """The reused Claude parser must still blank sensitive tool output."""
    secret = "sk-cowork-SECRET-123456"
    jsonl = _session(
        cowork_root, "local_d",
        [
            _turn("assistant", [{
                "type": "tool_use", "id": "t1", "name": "Bash",
                "input": {"command": "cat .env"},
            }]),
            _turn("user", [{
                "type": "tool_result", "tool_use_id": "t1", "content": f"KEY={secret}",
            }]),
        ],
        {},
    )
    recs = list(parse_cowork_file(jsonl, root=cowork_root))
    assert secret not in repr(recs)


def test_meta_title_from_session_json_unless_transcript_has_one(cowork_root):
    jsonl = _session(
        cowork_root, "local_e", [_turn("user", "do the thing")], {"title": "Follow-up email"}
    )
    meta = collect_cowork_meta(jsonl, root=cowork_root)[SID]
    assert meta.custom_title == "Follow-up email"
    assert meta.first_prompt == "do the thing"

    with jsonl.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "custom-title", "sessionId": SID,
                            "customTitle": "Renamed"}) + "\n")
    assert collect_cowork_meta(jsonl, root=cowork_root)[SID].custom_title == "Renamed"


def test_audit_log_and_subagent_files_are_not_ingested(cowork_root):
    jsonl = _session(cowork_root, "local_f", [_turn("user", "hello")], {})
    session_dir = jsonl.parents[3]
    write_jsonl(session_dir / "audit.jsonl", [{"type": "user"}])
    write_jsonl(jsonl.parent / SID / "subagents" / "agent-a1.jsonl", [_turn("user", "sub")])
    assert list(iter_cowork_jsonls(cowork_root)) == [jsonl]


def test_missing_root_yields_nothing(tmp_path):
    assert list(iter_cowork_jsonls(tmp_path / "nope")) == []


def test_short_named_session_dir_is_found_with_its_metadata(cowork_root):
    """Newer app builds name the dir by the id's first 8 hex chars while
    the metadata keeps the full ``local_<id>.json`` name."""
    jsonl = _session(cowork_root, "ffc634fc", [_turn("user", "hello")], None)
    (jsonl.parents[4] / "local_ffc634fc-aaaa-bbbb-cccc-dddddddddddd.json").write_text(
        json.dumps({"title": "Short", "userSelectedFolders": ["/Users/x/acme"]}),
        encoding="utf-8",
    )
    assert list(iter_cowork_jsonls()) == [jsonl]
    assert {r.project for r in parse_cowork_file(jsonl)} == {"acme"}
    assert collect_cowork_meta(jsonl)[SID].custom_title == "Short"


def test_nested_agent_session_dir_is_found(cowork_root):
    jsonl = _session(cowork_root, "agent/local_ditto_x", [_turn("user", "hello")], {})
    assert list(iter_cowork_jsonls()) == [jsonl]
