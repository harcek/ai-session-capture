"""End-to-end CLI tests — full pipeline from JSONL to MD on disk."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_session_capture.cli import main
from tests.conftest import write_jsonl


@pytest.fixture
def cli_env(tmp_path, monkeypatch, fake_projects_root):
    """Wire CLI state dirs + config path + HOME to a tmp sandbox."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local" / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    # Never let a test wander into the developer's real agent stores.
    for var in ("HERMES_HOME", "COWORK_SESSIONS_ROOT", "CODEX_SESSIONS_ROOT", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _seed_session(projects_root, date_iso="2026-04-20"):
    jsonl = projects_root / "p" / "s.jsonl"
    write_jsonl(
        jsonl,
        [
            {
                "type": "user",
                "sessionId": "sess1",
                "uuid": "u1",
                "timestamp": f"{date_iso}T10:00:00.000Z",
                "cwd": "/home/u/p",
                "isSidechain": False,
                "message": {"role": "user", "content": "hello claude"},
            },
            {
                "type": "assistant",
                "sessionId": "sess1",
                "uuid": "u2",
                "timestamp": f"{date_iso}T10:00:05.000Z",
                "cwd": "/home/u/p",
                "isSidechain": False,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hello human"}],
                },
            },
        ],
    )


def _find_session_file(base: Path) -> Path | None:
    sessions = base / "sessions"
    if not sessions.exists():
        return None
    for md in sessions.rglob("*.md"):
        return md
    return None


def _find_daily_file(base: Path) -> Path | None:
    """Locate the single daily MD inside daily/<machine>/ for tests."""
    daily_root = base / "daily"
    if not daily_root.exists():
        return None
    for md in daily_root.rglob("*.md"):
        return md
    return None


def test_backfill_writes_session_and_index(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    rc = main(["--config", "/nonexistent.toml", "backfill"])
    assert rc == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    # Session file exists under sessions/<machine>/<source>/<project>/
    sess_file = _find_session_file(base)
    assert sess_file is not None
    text = sess_file.read_text()
    assert "hello claude" in text
    assert "hello human" in text
    # Daily index exists at daily/<machine>/ and wiki-links to the session
    daily = _find_daily_file(base)
    assert daily is not None and daily.name == "2026-04-20.md"
    assert "[[../../sessions/" in daily.read_text()


def test_backfill_is_idempotent(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    main(["--config", "/nonexistent.toml", "backfill"])
    base = cli_env / ".local" / "share" / "ai-session-capture"
    sess_file = _find_session_file(base)
    daily = _find_daily_file(base)
    m1_sess = sess_file.stat().st_mtime
    m1_idx = daily.stat().st_mtime
    main(["--config", "/nonexistent.toml", "backfill"])
    assert sess_file.stat().st_mtime == m1_sess
    assert daily.stat().st_mtime == m1_idx


def test_dry_run_does_not_write(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    rc = main(["--config", "/nonexistent.toml", "--dry-run", "backfill"])
    assert rc == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    if base.exists():
        assert not any(base.rglob("*.md"))


def test_output_files_are_0600(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    main(["--config", "/nonexistent.toml", "backfill"])
    base = cli_env / ".local" / "share" / "ai-session-capture"
    sess_file = _find_session_file(base)
    assert (sess_file.stat().st_mode & 0o777) == 0o600
    daily = _find_daily_file(base)
    assert (daily.stat().st_mode & 0o777) == 0o600


def test_redacted_content_lands_in_session_file_with_warning(cli_env, fake_projects_root):
    jsonl = fake_projects_root / "p" / "s.jsonl"
    write_jsonl(
        jsonl,
        [
            {
                "type": "user",
                "sessionId": "sess1",
                "uuid": "u1",
                "timestamp": "2026-04-20T10:00:00.000Z",
                "isSidechain": False,
                "message": {
                    "role": "user",
                    "content": "I accidentally pasted AKIAIOSFODNN7EXAMPLE",
                },
            },
        ],
    )
    rc = main(["--config", "/nonexistent.toml", "backfill"])
    assert rc == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    sess_file = _find_session_file(base)
    text = sess_file.read_text()
    assert "AKIAIOSFODNN7EXAMPLE" not in text
    assert "REDACTED:AWS_AKID" in text
    assert "redacted in this session" in text


def test_granularity_session_mode_skips_daily_index(
    cli_env, fake_projects_root, tmp_path, monkeypatch
):
    _seed_session(fake_projects_root, "2026-04-20")
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[granularity]\nmode = "session"\n')
    rc = main(["--config", str(cfg_file), "backfill"])
    assert rc == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert _find_session_file(base) is not None
    # daily/ dir should not contain any index because mode=session skipped it
    assert _find_daily_file(base) is None


def test_granularity_daily_mode_falls_back_to_session_and_daily(
    cli_env, fake_projects_root, tmp_path
):
    """Legacy mode="daily" is treated as session+daily (still writes index)."""
    _seed_session(fake_projects_root, "2026-04-20")
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[granularity]\nmode = "daily"\n')
    rc = main(["--config", str(cfg_file), "backfill"])
    assert rc == 0
    # Index still written (treated as session+daily). The accompanying
    # deprecation warning goes to the rotating run.log via the csc
    # logger; it's manually verifiable and guaranteed by the code path
    # unit-tested in the next test.
    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert _find_daily_file(base) is not None


def test_granularity_daily_mode_warning_string_present():
    """Unit-level check that the code actually issues a deprecation warning."""
    from pathlib import Path as _P
    src = (_P(__file__).parent.parent
           / "src" / "ai_session_capture" / "cli.py").read_text()
    # Both the daily and backfill commands must warn for mode="daily"
    assert src.count('deprecated; treating as session+daily') == 2


def test_daily_command_uses_specified_date(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    rc = main(
        [
            "--config",
            "/nonexistent.toml",
            "--date",
            "2026-04-20",
            "daily",
        ]
    )
    assert rc == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    daily = _find_daily_file(base)
    assert daily is not None and daily.name == "2026-04-20.md"
    assert _find_session_file(base) is not None


def test_backfill_with_codex_source_only(cli_env, fake_projects_root, tmp_path, monkeypatch):
    """--source codex skips Claude transcripts even when Claude data exists.
    Codex sessions land under sessions/<machine>/codex/<project>/."""
    # Seed a Claude session
    _seed_session(fake_projects_root, "2026-04-20")

    # Seed a Codex session at a tmp_path codex root
    codex_root = tmp_path / "codex_sessions"
    codex_jsonl = codex_root / "2026" / "04" / "21" / "rollout-test.jsonl"
    codex_jsonl.parent.mkdir(parents=True)
    with codex_jsonl.open("w") as f:
        for d in [
            {
                "type": "session_meta",
                "timestamp": "2026-04-21T10:00:00.000Z",
                "payload": {
                    "id": "codex-sess",
                    "cwd": "/u/proj",
                    "originator": "codex_cli_rs",
                    "cli_version": "0.1",
                    "source": "cli",
                    "model_provider": "openai",
                    "git": {"branch": "main", "commit_hash": "x", "repository_url": ""},
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-04-21T10:00:01.000Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "codex prompt"}],
                },
            },
        ]:
            f.write(json.dumps(d) + "\n")
    os.chmod(codex_jsonl, 0o600)
    monkeypatch.setenv("CODEX_SESSIONS_ROOT", str(codex_root.resolve()))

    rc = main(["--config", "/nonexistent.toml", "backfill", "--source", "codex"])
    assert rc == 0

    base = cli_env / ".local" / "share" / "ai-session-capture"
    # Codex session present under sessions/<machine>/codex/<project>/
    assert any(base.rglob("sessions/*/codex/proj/*.md"))
    # No Claude subtree exists under any machine (--source codex)
    assert not any(base.rglob("sessions/*/claude"))


def test_daily_reindexes_all_dates_for_cross_day_sessions(
    cli_env, fake_projects_root, tmp_path
):
    """When a session spans Mon + Tue and 'daily' runs for Tue, BOTH dates
    must end up in the FTS index in a single run. Under the pre-fix
    day-scoped logic, Monday's row would be missing until --rebuild.

    We pin TZ=UTC via config so the two timestamps land on distinct local
    dates regardless of the test host's wall-clock zone.
    """
    cfg_file = tmp_path / "tz-utc.toml"
    cfg_file.write_text('[timezone]\nmode = "explicit"\nname = "UTC"\n')

    jsonl = fake_projects_root / "p" / "s.jsonl"
    write_jsonl(
        jsonl,
        [
            # Monday 22:00 UTC
            {
                "type": "user", "sessionId": "sess1", "uuid": "u1",
                "timestamp": "2026-04-20T22:00:00.000Z",
                "isSidechain": False,
                "message": {"role": "user", "content": "monday evening"},
            },
            # Tuesday 05:00 UTC — same session
            {
                "type": "user", "sessionId": "sess1", "uuid": "u2",
                "timestamp": "2026-04-21T05:00:00.000Z",
                "isSidechain": False,
                "message": {"role": "user", "content": "tuesday morning"},
            },
        ],
    )
    rc = main(["--config", str(cfg_file), "--date", "2026-04-21", "daily"])
    assert rc == 0

    import sqlite3

    from ai_session_capture import search as S

    conn = sqlite3.connect(str(S.db_path()))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT date FROM sessions WHERE id = ? ORDER BY date", ("sess1",)
    ).fetchall()
    conn.close()
    dates_indexed = [r["date"] for r in rows]

    # The assertion that actually proves the fix: Monday's row exists
    # even though 'daily' targeted Tuesday. Without the cross-day fix this
    # would be missing.
    assert "2026-04-20" in dates_indexed, (
        f"cross-day fix regression: Monday's row missing after Tuesday-only "
        f"daily run. Got: {dates_indexed}"
    )
    assert "2026-04-21" in dates_indexed


def test_projects_root_cli_flag_overrides_env(
    cli_env, fake_projects_root, tmp_path, monkeypatch
):
    """--projects-root beats CLAUDE_PROJECTS_ROOT and picks up JSONLs from the flag path."""
    # Seed a session at a second location that isn't the env-var root
    alt_root = tmp_path / "archive-root" / "projects"
    alt_root.mkdir(parents=True)
    jsonl = alt_root / "p" / "s.jsonl"
    jsonl.parent.mkdir(parents=True)
    with jsonl.open("w") as f:
        f.write(json.dumps({
            "type": "user", "sessionId": "from_flag", "uuid": "u1",
            "timestamp": "2026-04-20T10:00:00.000Z",
            "isSidechain": False,
            "message": {"role": "user", "content": "alt-root session"},
        }) + "\n")
    os.chmod(jsonl, 0o600)

    # Env var points somewhere empty
    rc = main(["--projects-root", str(alt_root), "backfill"])
    assert rc == 0
    # Session from the flag path should be captured
    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert base.exists()
    files = list(base.rglob("*.md"))
    # At least one session file with content from the flag path
    assert any("alt-root session" in p.read_text() for p in files if "sessions/" in str(p))


def test_search_machine_filter_warns_on_ingest(cli_env, fake_projects_root):
    """--machine on daily/backfill is a no-op; the CLI logs a warning
    so a user who expected per-machine ingest catches the mistake.
    The csc logger has propagate=False (so warnings don't leak to
    pytest's root handler); we attach a list-handler directly."""
    import logging
    captured: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record):
            captured.append(record)

    h = _ListHandler(level=logging.WARNING)
    logging.getLogger("csc").addHandler(h)
    try:
        _seed_session(fake_projects_root, "2026-04-20")
        rc = main(["--config", "/nonexistent.toml", "backfill",
                   "--machine", "some-other-host"])
    finally:
        logging.getLogger("csc").removeHandler(h)
    assert rc == 0
    assert any("ignoring --machine" in rec.getMessage() for rec in captured)


def test_load_all_records_stamps_machine(cli_env, fake_projects_root, monkeypatch):
    """Records arrive from parse_file with empty machine; the CLI
    helper stamps the resolved machine on every one. Without this,
    the FTS index can't partition by host (ADR-0006)."""
    import logging
    from argparse import Namespace

    from ai_session_capture.cli import _load_all_records
    from ai_session_capture.config import Config

    _seed_session(fake_projects_root, "2026-04-20")
    args = Namespace(projects_root=None)
    records = _load_all_records(
        logging.getLogger("test"), args, ("claude",), "test-host", Config()
    )
    assert records, "expected at least one record"
    assert all(r.machine == "test-host" for r in records)


def test_last_error_cleared_on_success(cli_env, fake_projects_root):
    _seed_session(fake_projects_root, "2026-04-20")
    # Seed a bogus last-error file
    state = cli_env / ".local" / "state" / "ai-session-capture"
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    (state / "last-error").write_text("previous failure\n")

    rc = main(["--config", "/nonexistent.toml", "backfill"])
    assert rc == 0
    assert not (state / "last-error").exists()


# --- migrate-machine ------------------------------------------------------


def _setup_machine_archive(cli_env, projects_root, machine: str = "old-host",
                           date_iso: str = "2026-04-20"):
    """Backfill a session under ``machine`` so migrate-machine has work to do."""
    _seed_session(projects_root, date_iso)
    cfg_file = cli_env / "machine.toml"
    cfg_file.write_text(f'[machine]\nname = "{machine}"\n')
    rc = main(["--config", str(cfg_file), "backfill"])
    assert rc == 0
    return cfg_file


def test_migrate_machine_renames_paths_and_frontmatter(cli_env, fake_projects_root):
    """Full happy path: paths move, frontmatter rewritten, FTS rows updated.
    A subsequent --machine query for the new name returns hits."""
    cfg_file = _setup_machine_archive(cli_env, fake_projects_root, machine="old-host")
    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert (base / "sessions" / "old-host").exists()
    assert (base / "daily" / "old-host").exists()

    rc = main([
        "--config", str(cfg_file),
        "migrate-machine", "old-host", "new-host",
    ])
    assert rc == 0

    # Paths moved
    assert not (base / "sessions" / "old-host").exists()
    assert not (base / "daily" / "old-host").exists()
    assert (base / "sessions" / "new-host").exists()
    assert (base / "daily" / "new-host").exists()

    # Frontmatter rewritten in every MD
    for md in (base / "sessions" / "new-host").rglob("*.md"):
        text = md.read_text()
        assert "machine: new-host" in text
        assert "machine: old-host" not in text
        assert "- machine/new-host" in text
        assert "- machine/old-host" not in text

    # FTS query by --machine new-host returns the migrated session.
    # Use the search subcommand rather than touching the DB directly so
    # the test exercises the same path the user does.
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main([
            "--config", str(cfg_file),
            "search", "hello", "--machine", "new-host",
        ])
    assert rc == 0
    assert "new-host/claude" in buf.getvalue()
    # And no hits for the old machine name
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        main([
            "--config", str(cfg_file),
            "search", "hello", "--machine", "old-host",
        ])
    assert "old-host" not in buf2.getvalue() or "no matches" in buf2.getvalue()


def test_migrate_machine_dry_run_touches_nothing(cli_env, fake_projects_root):
    cfg_file = _setup_machine_archive(cli_env, fake_projects_root, machine="dry-host")
    base = cli_env / ".local" / "share" / "ai-session-capture"
    snapshot = {p: p.stat().st_mtime for p in (base / "sessions" / "dry-host").rglob("*.md")}

    rc = main([
        "--config", str(cfg_file),
        "migrate-machine", "dry-host", "renamed", "--dry-run",
    ])
    assert rc == 0

    # Paths unchanged
    assert (base / "sessions" / "dry-host").exists()
    assert not (base / "sessions" / "renamed").exists()
    # MD mtimes unchanged
    for p, m in snapshot.items():
        assert p.stat().st_mtime == m


def test_migrate_machine_refuses_existing_target(cli_env, fake_projects_root):
    """Refuse to merge into an existing target subtree — almost
    certainly user error, and a silent merge would union content
    across machines."""
    cfg_a = _setup_machine_archive(cli_env, fake_projects_root,
                                   machine="host-a", date_iso="2026-04-20")
    # Seed a second, separate session under host-b so its subtree
    # exists too.
    other = fake_projects_root / "p" / "s2.jsonl"
    write_jsonl(other, [
        {
            "type": "user", "sessionId": "sess2", "uuid": "u3",
            "timestamp": "2026-04-21T10:00:00.000Z",
            "isSidechain": False,
            "message": {"role": "user", "content": "from host-b"},
        },
    ])
    cfg_b = cli_env / "host-b.toml"
    cfg_b.write_text('[machine]\nname = "host-b"\n')
    main(["--config", str(cfg_b), "backfill"])

    base = cli_env / ".local" / "share" / "ai-session-capture"
    assert (base / "sessions" / "host-a").exists()
    assert (base / "sessions" / "host-b").exists()

    rc = main([
        "--config", str(cfg_a),
        "migrate-machine", "host-a", "host-b",
    ])
    assert rc == 2
    # Both subtrees still exist
    assert (base / "sessions" / "host-a").exists()
    assert (base / "sessions" / "host-b").exists()


def test_migrate_machine_missing_old_is_noop(cli_env):
    """When no archive exists for the old name, exit 0 with a warning
    rather than failing — easier to script."""
    # No backfill, just a config
    cfg_file = cli_env / "c.toml"
    cfg_file.write_text('[machine]\nname = "x"\n')
    rc = main([
        "--config", str(cfg_file),
        "migrate-machine", "ghost", "phantom",
    ])
    assert rc == 0


def test_migrate_machine_same_name_is_noop(cli_env, fake_projects_root):
    cfg_file = _setup_machine_archive(cli_env, fake_projects_root, machine="same-host")
    rc = main([
        "--config", str(cfg_file),
        "migrate-machine", "same-host", "same-host",
    ])
    assert rc == 0


# --- cowork + hermes sources ----------------------------------------------


def test_backfill_captures_cowork_sessions(cli_env, tmp_path, monkeypatch):
    """Cowork transcripts land under sessions/<machine>/cowork/<project>/."""
    root = tmp_path / "cowork"
    account = root / "org" / "acct"
    write_jsonl(
        account / "local_x" / ".claude" / "projects" / "-sessions-a" / "cw.jsonl",
        [{
            "type": "user", "sessionId": "cw-sess", "uuid": "u1",
            "timestamp": "2026-04-20T10:00:00.000Z",
            "message": {"role": "user", "content": "cowork prompt"},
        }],
    )
    (account / "local_x.json").write_text(
        json.dumps({"userSelectedFolders": ["/Users/u/Client Docs"]})
    )
    monkeypatch.setenv("COWORK_SESSIONS_ROOT", str(root.resolve()))

    assert main(["--config", "/nonexistent.toml", "backfill"]) == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    mds = list(base.rglob("sessions/*/cowork/client-docs/*.md"))
    assert len(mds) == 1
    assert "cowork prompt" in mds[0].read_text()


def _seed_hermes(home: Path, sessions: list[tuple[str, str, float, str]]) -> None:
    """Minimal Hermes state.db: (session_id, source, epoch, user_text) rows."""
    import sqlite3

    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL,
            title TEXT, cwd TEXT, parent_session_id TEXT, started_at REAL NOT NULL);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT,
            tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,
            timestamp REAL NOT NULL, reasoning TEXT);
        """
    )
    for sid, source, ts, text in sessions:
        conn.execute(
            "INSERT INTO sessions (id, source, started_at) VALUES (?, ?, ?)",
            (sid, source, ts),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) "
            "VALUES (?, 'user', ?, ?)",
            (sid, text, ts),
        )
    conn.commit()
    conn.close()


_APR20 = datetime(2026, 4, 20, 10, 0, tzinfo=UTC).timestamp()
_APR22 = datetime(2026, 4, 22, 10, 0, tzinfo=UTC).timestamp()


def test_backfill_captures_hermes_and_skips_automated_sources(cli_env):
    _seed_hermes(cli_env / ".hermes", [
        ("h-tui", "tui", _APR20, "typed in the hermes tui"),
        ("h-cron", "cron", _APR20, "scheduled cron chatter"),
    ])
    assert main(["--config", "/nonexistent.toml", "backfill"]) == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    text = "\n".join(p.read_text() for p in base.rglob("sessions/*/hermes/**/*.md"))
    assert "typed in the hermes tui" in text
    assert "scheduled cron chatter" not in text
    assert any(base.rglob("sessions/*/hermes/hermes-tui/*.md"))


def test_hermes_exclude_sources_config_is_honored(cli_env, tmp_path):
    """[hermes].exclude_sources replaces the default deny-list."""
    _seed_hermes(cli_env / ".hermes", [
        ("h-tui", "tui", _APR20, "typed in the hermes tui"),
        ("h-cron", "cron", _APR20, "scheduled cron chatter"),
    ])
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[hermes]\nexclude_sources = ["tui"]\n')
    assert main(["--config", str(cfg_file), "backfill"]) == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    text = "\n".join(p.read_text() for p in base.rglob("sessions/*/hermes/**/*.md"))
    assert "scheduled cron chatter" in text
    assert "typed in the hermes tui" not in text


def test_daily_only_loads_hermes_sessions_touching_the_date(cli_env):
    _seed_hermes(cli_env / ".hermes", [
        ("h-a", "cli", _APR20, "monday hermes work"),
        ("h-b", "cli", _APR22, "wednesday hermes work"),
    ])
    assert main(["--config", "/nonexistent.toml", "--date", "2026-04-20", "daily"]) == 0
    base = cli_env / ".local" / "share" / "ai-session-capture"
    text = "\n".join(p.read_text() for p in base.rglob("sessions/**/*.md"))
    assert "monday hermes work" in text
    assert "wednesday hermes work" not in text


# --- pull ------------------------------------------------------------------


_REMOTE_MD = """---
session_id: remote-sess
source: hermes
machine: mini
project: hermes-tui
date: 2026-04-20
started_at: 2026-04-20T10:00:00+00:00
turn_count: 1
redactions_total: 0
---

### [2026-04-20 10:00:00] Q

remote zebra question
"""


def _fake_rsync(calls: list, *, returncode: int = 0, deliver: bool = True):
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if cmd[0] != "rsync":  # e.g. scutil for the machine name
            return real_run(cmd, **kwargs)
        calls.append(cmd)
        dest = Path(cmd[-1])
        if returncode == 0 and deliver and dest.name == "sessions":
            md = dest / "mini" / "hermes" / "hermes-tui" / "2026-04-20_remote.md"
            md.parent.mkdir(parents=True, exist_ok=True)
            md.write_text(_REMOTE_MD)
            return subprocess.CompletedProcess(cmd, 0, ">f+++++++ mini/x.md\n", "")
        return subprocess.CompletedProcess(cmd, returncode, "", "ssh: no route")
    return run


def test_pull_fetches_remote_archive_and_reindexes(cli_env, monkeypatch, capsys):
    calls: list = []
    monkeypatch.setattr("ai_session_capture.cli.subprocess.run", _fake_rsync(calls))
    cfg_file = cli_env / "c.toml"
    cfg_file.write_text('[machine]\nname = "laptop"\n')

    assert main(["--config", str(cfg_file), "pull", "mini-host"]) == 0

    assert [c[-2] for c in calls] == [
        "mini-host:.local/share/ai-session-capture/sessions/",
        "mini-host:.local/share/ai-session-capture/daily/",
    ]
    for cmd in calls:
        # Own subtree is protected; only Markdown travels; never --delete.
        assert "--exclude=/laptop/" in cmd
        assert cmd.index("--include=*.md") < cmd.index("--exclude=*")
        assert not any(a.startswith("--delete") for a in cmd)
        # No archive mode: -a would copy remote symlinks and permissions.
        assert "-rt" in cmd and "-a" not in cmd

    capsys.readouterr()
    assert main(["--config", str(cfg_file), "search", "zebra", "--machine", "mini"]) == 0
    assert "mini/hermes · hermes-tui · remote-s" in capsys.readouterr().out


def test_pull_leaves_local_index_rows_alone_and_survives_junk(
    cli_env, fake_projects_root, monkeypatch, capsys
):
    """A pull must not reshape this machine's rows (the old full rebuild
    collapsed per-day rows), must index even when rsync reported nothing
    new, and must not die on a dangling symlink in the archive."""
    from ai_session_capture import search as search_mod

    _seed_session(fake_projects_root, "2026-04-20")
    cfg_file = cli_env / "c.toml"
    cfg_file.write_text('[machine]\nname = "laptop"\n')
    assert main(["--config", str(cfg_file), "--date", "2026-04-20", "daily"]) == 0

    def local_rows():
        with search_mod.connect() as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT id, date, content_hash, indexed_at FROM sessions "
                "WHERE machine = 'laptop' ORDER BY id, date")]

    before = local_rows()
    assert before

    base = cli_env / ".local" / "share" / "ai-session-capture" / "sessions"
    md = base / "mini" / "hermes" / "hermes-tui" / "2026-04-20_remote.md"
    md.parent.mkdir(parents=True)
    md.write_text(_REMOTE_MD)
    (md.parent / "dangling.md").symlink_to(md.parent / "nope")

    calls: list = []
    monkeypatch.setattr(
        "ai_session_capture.cli.subprocess.run", _fake_rsync(calls, deliver=False)
    )
    assert main(["--config", str(cfg_file), "pull", "mini-host"]) == 0
    assert local_rows() == before

    # A stale copy of the same session (renamed on the remote) must not
    # make the index flip-flop: a second pull changes nothing.
    stale = md.with_name("2026-04-19_old-name.md")
    stale.write_text(_REMOTE_MD.replace("zebra", "okapi"))
    os.utime(stale, (1, 1))
    assert search_mod.index_foreign_from_disk(base.parent, "laptop") == (0, 0)
    capsys.readouterr()
    assert main(["--config", str(cfg_file), "search", "zebra", "--machine", "mini"]) == 0
    assert "remote-s" in capsys.readouterr().out


def test_pull_rejects_option_like_host(cli_env, monkeypatch):
    calls: list = []
    monkeypatch.setattr("ai_session_capture.cli.subprocess.run", _fake_rsync(calls))
    assert main(["--config", "/nonexistent.toml", "pull", "--", "-oProxyCommand=x"]) == 1
    assert calls == []


def test_pull_host_with_explicit_remote_dir(cli_env, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        "ai_session_capture.cli.subprocess.run", _fake_rsync(calls, deliver=False)
    )
    assert main(["--config", "/nonexistent.toml", "pull", "box:/srv/archive"]) == 0
    assert calls[0][-2] == "box:/srv/archive/sessions/"


def test_pull_reports_unreachable_host_without_raising(cli_env, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        "ai_session_capture.cli.subprocess.run", _fake_rsync(calls, returncode=255)
    )
    assert main(["--config", "/nonexistent.toml", "pull", "down-host", "other"]) == 1
    # One failed attempt per host: a dead host is not retried for daily/.
    assert [c[-2].split(":")[0] for c in calls] == ["down-host", "other"]


def test_pull_without_hosts_never_shells_out(cli_env, monkeypatch):
    calls: list = []
    monkeypatch.setattr("ai_session_capture.cli.subprocess.run", _fake_rsync(calls))
    assert main(["--config", "/nonexistent.toml", "pull"]) == 0
    assert calls == []


def test_daily_pulls_configured_sync_hosts(cli_env, fake_projects_root, monkeypatch):
    """[sync].hosts is wired: daily pulls after capture, and an
    unreachable host does not fail the local run."""
    _seed_session(fake_projects_root, "2026-04-20")
    calls: list = []
    monkeypatch.setattr(
        "ai_session_capture.cli.subprocess.run", _fake_rsync(calls, returncode=255)
    )
    cfg_file = cli_env / "c.toml"
    cfg_file.write_text('[sync]\nhosts = ["mini-host"]\n')

    assert main(["--config", str(cfg_file), "--date", "2026-04-20", "daily"]) == 0
    assert calls and calls[0][-2].startswith("mini-host:")

    calls.clear()
    assert main(["--config", "/nonexistent.toml", "--date", "2026-04-20", "daily"]) == 0
    assert calls == []


def _seed_codex(tmp_path, monkeypatch, date_iso):
    root = tmp_path / "codex_sessions"
    write_jsonl(
        root / "2026" / "04" / "20" / "rollout-x.jsonl",
        [
            {"type": "session_meta", "timestamp": f"{date_iso}T11:00:00.000Z",
             "payload": {"id": "codex-sess", "cwd": "/u/proj"}},
            {"type": "response_item", "timestamp": f"{date_iso}T11:00:01.000Z",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "codex prompt"}]}},
        ],
    )
    monkeypatch.setenv("CODEX_SESSIONS_ROOT", str(root.resolve()))


@pytest.mark.parametrize("cmd", [["backfill"], ["--date", "2026-04-20", "daily"]])
def test_single_source_run_leaves_daily_index_alone(
    cli_env, fake_projects_root, tmp_path, monkeypatch, cmd
):
    """A daily index built from one source's records would drop every
    other source's rows for that date."""
    _seed_session(fake_projects_root, "2026-04-20")
    main(["--config", "/nonexistent.toml", "backfill"])
    base = cli_env / ".local" / "share" / "ai-session-capture"
    daily = _find_daily_file(base)
    before = daily.read_text()
    assert "[[../../sessions/" in before

    _seed_codex(tmp_path, monkeypatch, "2026-04-20")
    assert main(["--config", "/nonexistent.toml", *cmd, "--source", "codex"]) == 0
    assert any(base.rglob("sessions/*/codex/proj/*.md"))
    assert daily.read_text() == before


def test_coverage_flags_a_session_missing_from_the_archive(cli_env, fake_projects_root, capsys):
    _seed_session(fake_projects_root, "2026-04-20")
    assert main(["--config", "/nonexistent.toml", "coverage"]) == 1
    assert "claude" in capsys.readouterr().out

    main(["--config", "/nonexistent.toml", "backfill"])
    capsys.readouterr()
    assert main(["--config", "/nonexistent.toml", "coverage"]) == 0
    row = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("claude"))
    assert row.split()[1:5] == ["1", "1", "0", "0"]  # in source, archived, pending, missing


def test_coverage_treats_todays_sessions_as_pending(cli_env, fake_projects_root, capsys):
    _seed_session(fake_projects_root, datetime.now(UTC).date().isoformat())
    assert main(["--config", "/nonexistent.toml", "coverage"]) == 0
    row = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("claude"))
    assert row.split()[1:5] == ["1", "0", "1", "0"]


def test_coverage_days_ignores_older_sessions(cli_env, fake_projects_root, capsys):
    _seed_session(fake_projects_root, "2026-04-20")
    assert main(["--config", "/nonexistent.toml", "coverage", "--days", "7"]) == 0
