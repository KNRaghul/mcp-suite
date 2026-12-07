"""privacy_handoff v0.3: offline key rotation / plaintext->encrypted migration, the running-server
key guard, and the audit trail."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from mcp.client.stdio import get_default_environment

from mcp_suite.servers.privacy_handoff.crypto import CipherError, FernetCipher, PlainCipher
from mcp_suite.servers.privacy_handoff.keytool import run
from mcp_suite.servers.privacy_handoff.store import HandoffStore
from tests.conftest import PY, ROOT, full_dump, text_of
from tests.test_privacy_handoff_v2 import HOST, add, handoff

SECRET = "hunter2-prod-password"


def _seed(store: HandoffStore) -> None:
    store.upsert_task(
        task_id="t",
        goal=f"Fix timeouts on {HOST}",
        goal_tier="local_only",
        status=None,
        actor="local",
    )
    add(store, HOST, "local_only", kind="HOST", label="prod DB host")
    add(store, SECRET, "local_only", kind="SECRET")
    add(store, f"p99 is 4.2s on {HOST}")


def _snapshot(store: HandoffStore) -> dict[str, object]:
    return {"cloud": store.render("t", "cloud"), "local": store.render("t", "local")}


def _raw_dump(db: Path) -> bytes:
    conn = sqlite3.connect(db)
    try:
        return "\n".join(conn.iterdump()).encode()
    finally:
        conn.close()


def _keytool(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PY, "-m", "mcp_suite.servers.privacy_handoff.keytool", *args],
        cwd=ROOT,
        env={**get_default_environment(), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


# ---------------------------------------------------------------- rotate / encrypt
def test_rotate_moves_everything_to_the_new_key(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    store = HandoffStore(db, cipher=FernetCipher(old), scrub_variants=True)
    _seed(store)
    before = _snapshot(store)
    store.db.close()

    counts = run("rotate", str(db), {"HANDOFF_KEY": old, "HANDOFF_NEW_KEY": new})
    assert counts == {"tasks": 1, "task_items": 3, "token_map": 3, "token_aliases": 2}

    with pytest.raises(CipherError, match="wrong HANDOFF_KEY"):
        HandoffStore(db, cipher=FernetCipher(old))
    rotated = HandoffStore(db, cipher=FernetCipher(new), scrub_variants=True)
    assert _snapshot(rotated) == before  # same tokens, same values, same redaction
    # Digests were recomputed: dedup and token lookup still work under the new HMAC key.
    assert add(rotated, HOST, "local_only")["created"] is False
    assert rotated.scrub("ping db-prod-01 now") == "ping [HOST_1] now"  # alias digest too
    raw = _raw_dump(db)
    assert HOST.encode() not in raw and SECRET.encode() not in raw


def test_encrypt_migrates_a_plaintext_database(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    store = HandoffStore(db)
    _seed(store)
    before = _snapshot(store)
    store.db.close()
    assert SECRET.encode() in _raw_dump(db)

    key = Fernet.generate_key().decode()
    run("encrypt", str(db), {"HANDOFF_NEW_KEY": key})

    raw = _raw_dump(db)
    assert SECRET.encode() not in raw and HOST.encode() not in raw
    with pytest.raises(CipherError, match="encryption='fernet'"):
        HandoffStore(db, cipher=PlainCipher())
    assert _snapshot(HandoffStore(db, cipher=FernetCipher(key))) == before


@pytest.mark.parametrize(
    ("command", "env", "message"),
    [
        ("rotate", {"HANDOFF_NEW_KEY": "x"}, "needs HANDOFF_KEY"),
        ("encrypt", {"HANDOFF_KEY": "k", "HANDOFF_NEW_KEY": "n"}, "unset HANDOFF_KEY"),
        ("encrypt", {}, "set HANDOFF_NEW_KEY"),
        ("rotate", {"HANDOFF_KEY": "same", "HANDOFF_NEW_KEY": "same"}, "same as HANDOFF_KEY"),
    ],
)
def test_keytool_refuses_bad_key_combinations(
    tmp_path: Path, command: str, env: dict[str, str], message: str
) -> None:
    with pytest.raises(CipherError, match=message):
        run(command, str(tmp_path / "h.db"), env)


def test_rotate_with_wrong_current_key_changes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    key = Fernet.generate_key().decode()
    store = HandoffStore(db, cipher=FernetCipher(key))
    _seed(store)
    store.db.close()
    before = _raw_dump(db)
    wrong, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    with pytest.raises(CipherError, match="wrong HANDOFF_KEY"):
        run("rotate", str(db), {"HANDOFF_KEY": wrong, "HANDOFF_NEW_KEY": new})
    assert _raw_dump(db) == before


def test_keytool_cli_exit_codes(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    HandoffStore(db).db.close()
    key = Fernet.generate_key().decode()
    ok = _keytool("encrypt", "--db", str(db), env={"HANDOFF_NEW_KEY": key})
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout == ""  # logs go to stderr
    assert "encrypt done" in ok.stderr and key not in ok.stderr
    again = _keytool("encrypt", "--db", str(db), env={"HANDOFF_NEW_KEY": key})
    assert again.returncode == 2 and "encryption='fernet'" in again.stderr
    missing = _keytool("rotate", "--db", str(tmp_path / "nope.db"), env={})
    assert missing.returncode == 2 and "no database" in missing.stderr


# ---------------------------------------------------------------- running-server guard
def test_running_store_refuses_writes_after_rotation(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    key, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    running = HandoffStore(db, cipher=FernetCipher(key))
    _seed(running)
    run("rotate", str(db), {"HANDOFF_KEY": key, "HANDOFF_NEW_KEY": new})
    with pytest.raises(CipherError, match="was changed while this server was running"):
        add(running, "another fact")
    with pytest.raises(CipherError, match="changed while"):
        running.upsert_task(task_id="t", goal=None, goal_tier=None, status="done", actor="local")
    with pytest.raises(CipherError, match="changed while"):
        running.remove_item(task_id="t", item_id=1, actor="local")
    # Nothing written under the stale key: the new-key store reads everything cleanly.
    fresh = HandoffStore(db, cipher=FernetCipher(new))
    assert len(fresh.render("t", "local")["verified_facts"]) == 3


def test_running_plaintext_store_refuses_writes_after_encrypt(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    running = HandoffStore(db)
    _seed(running)
    run("encrypt", str(db), {"HANDOFF_NEW_KEY": Fernet.generate_key().decode()})
    with pytest.raises(CipherError, match="changed while"):
        add(running, "plaintext would leak here")
    assert b"plaintext would leak here" not in _raw_dump(db)


# ---------------------------------------------------------------- audit trail
def test_audit_is_off_by_default_and_never_stores_values(tmp_path: Path) -> None:
    store = HandoffStore(tmp_path / "h.db")
    store.record_audit(mode="local", action="add_fact", task_id="t")
    assert store.audit_log() == []

    audited = HandoffStore(tmp_path / "a.db", audit=True)
    audited.record_audit(mode="cloud", action="read_state", task_id="t", detail="x")
    audited.record_audit(
        mode="local", action="add_fact", task_id="u", item_id=3, auto_upgraded=True
    )
    rows = audited.audit_log()
    assert [r["action"] for r in rows] == ["add_fact", "read_state"]  # newest first
    assert rows[0]["auto_upgraded"] is True and rows[0]["item_id"] == 3
    assert [r["task_id"] for r in audited.audit_log("t")] == ["t"]
    assert len(audited.audit_log(limit=1)) == 1


async def test_audit_trail_end_to_end_across_both_sides(tmp_path: Path) -> None:
    db = tmp_path / "audit.db"
    env = {"HANDOFF_AUDIT": "1"}
    async with handoff(db, "local", env) as local:
        tid = "t1"
        await local.call_tool("create_or_update_task", {"goal": "Fix timeouts", "task_id": tid})
        await local.call_tool("create_or_update_task", {"task_id": tid, "status": "blocked"})
        await local.call_tool(
            "add_task_fact",
            {"task_id": tid, "section": "verified_facts", "value": HOST, "tier": "local_only"},
        )
    async with handoff(db, "cloud", env) as cloud:
        leak = await cloud.call_tool(
            "add_task_fact",
            {"task_id": tid, "section": "next_steps", "value": "email bob@corp.example.com"},
        )
        assert leak.structured_content["tier_auto_upgraded"] is True
        await cloud.call_tool("get_handoff_state", {"task_id": tid})
        await cloud.call_tool("list_tasks", {})
        cloud_tools = {t.name for t in (await cloud.list_tools()).tools}
        assert "get_audit_log" not in cloud_tools  # local only
    async with handoff(db, "local", env) as local:
        res = await local.call_tool("get_audit_log", {"task_id": tid})
        assert not res.is_error, text_of(res)
        log = res.structured_content
        assert log is not None and log["enabled"] is True
        entries = list(reversed(log["entries"]))
        assert [(e["mode"], e["action"], e["auto_upgraded"]) for e in entries] == [
            ("local", "create_task", False),
            ("local", "update_task", False),
            ("local", "add_fact", False),
            ("cloud", "add_fact", True),
            ("cloud", "read_state", False),
        ]
        dump = full_dump(res)
        assert HOST not in dump and "bob@corp.example.com" not in dump
        everything = await local.call_tool("get_audit_log", {})
        assert any(
            e["action"] == "list_tasks" and e["mode"] == "cloud"
            for e in everything.structured_content["entries"]
        )


async def test_audit_tool_reports_disabled(tmp_path: Path) -> None:
    async with handoff(tmp_path / "off.db", "local", {}) as local:
        await local.call_tool("create_or_update_task", {"goal": "x"})
        res = await local.call_tool("get_audit_log", {})
        assert res.structured_content == {"enabled": False, "entries": []}
