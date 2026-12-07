"""privacy_handoff v0.2: secret scan, remove_task_fact, host variants, encryption at rest."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.stdio import get_default_environment

from mcp_suite.servers.privacy_handoff.crypto import CipherError, FernetCipher, PlainCipher
from mcp_suite.servers.privacy_handoff.store import (
    HandoffError,
    HandoffStore,
    find_sensitive,
    host_variants,
)
from tests.conftest import PY, ROOT, full_dump, text_of

HOST = "db-prod-01.corp.internal"


def add(store: HandoffStore, value: str, tier: str = "public", **kw: Any) -> dict[str, Any]:
    return store.add_item(
        task_id=kw.pop("task_id", "t"),
        section=kw.pop("section", "verified_facts"),
        value=value,
        tier=tier,  # type: ignore[arg-type]
        kind=kw.pop("kind", None),
        label=kw.pop("label", None),
        actor=kw.pop("actor", "local"),
    )


@pytest.fixture
def store(tmp_path: Path) -> HandoffStore:
    s = HandoffStore(tmp_path / "h.db")
    s.upsert_task(task_id="t", goal="Fix timeouts", goal_tier=None, status=None, actor="local")
    return s


# ---------------------------------------------------------------- secret scan (#6)
@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIE...", "SECRET"),
        ("key AKIAIOSFODNN7EXAMPLE leaked", "SECRET"),
        ("token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123", "SECRET"),
        ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "SECRET"),
        ("xoxb-123456789012-abcdefghij", "SECRET"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N", "SECRET"),
        ("set password=hunter22 in the env", "SECRET"),
        ("postgres://admin:pa55word@10.0.0.5:5432/app", "SECRET"),
        ("mail alice.smith@example.com about it", "EMAIL"),
        ("replica at 10.20.30.40 lags", "HOST"),
        ("restart cache01.corp now", "HOST"),
    ],
)
def test_find_sensitive_positive(text: str, kind: str) -> None:
    found = find_sensitive(text)
    assert found is not None and found[0] == kind


@pytest.mark.parametrize(
    "text",
    [
        "Fix payment timeouts",
        "commit a1b2c3d raised pool size to 50",
        "upgrade to version 1.24.3",
        "999.1.1.1 is not an IP",
        "the password policy needs review",
        "pgbouncer pool saturates at 4.2s p99",
    ],
)
def test_find_sensitive_negative(text: str) -> None:
    assert find_sensitive(text) is None


def test_public_secret_is_auto_upgraded_and_hidden(store: HandoffStore) -> None:
    result = add(store, "on-call is alice.smith@example.com", actor="cloud")
    assert result["tier"] == "local_only" and result["tier_auto_upgraded"] is True
    assert result["upgrade_reason"] == "looks like it contains: email address"
    assert result["token"] == "[EMAIL_1]"
    cloud = store.render("t", "cloud")
    assert "alice" not in repr(cloud)
    assert cloud["verified_facts"][0]["value"] == "[EMAIL_1]"
    assert store.render("t", "local")["verified_facts"][0]["value"] == (
        "on-call is alice.smith@example.com"
    )


def test_registered_secret_keeps_public_context(store: HandoffStore) -> None:
    add(store, HOST, "local_only")
    result = add(store, f"p99 4.2s on {HOST}")
    assert result["tier"] == "public" and result["tier_auto_upgraded"] is False
    assert store.render("t", "cloud")["verified_facts"][1]["value"] == "p99 4.2s on [HOST_1]"


def test_secret_goal_is_auto_upgraded(tmp_path: Path) -> None:
    s = HandoffStore(tmp_path / "g.db")
    s.upsert_task(
        task_id="g", goal="rotate AKIAIOSFODNN7EXAMPLE", goal_tier=None, status=None, actor="cloud"
    )
    cloud = s.render("g", "cloud")
    assert cloud["goal_tier"] == "local_only" and cloud["goal"] == "[GOAL_1]"


# ---------------------------------------------------------------- remove_task_fact (#7)
def test_remove_item_deletes_but_keeps_token_scrubbing(store: HandoffStore) -> None:
    secret = add(store, HOST, "local_only")
    note = add(store, "check the pool size")
    removed = store.remove_item(task_id="t", item_id=secret["item_id"], actor="local")
    assert removed["value"] == HOST and removed["token"] == "[HOST_1]"
    facts = store.render("t", "cloud")["verified_facts"]
    assert [f["id"] for f in facts] == [note["item_id"]]
    add(store, f"{HOST} is back", actor="local")  # still scrubbed after removal
    assert store.render("t", "cloud")["verified_facts"][-1]["value"] == "[HOST_1] is back"
    with pytest.raises(HandoffError, match="No item"):
        store.remove_item(task_id="t", item_id=secret["item_id"], actor="local")


# ---------------------------------------------------------------- host variants (#8)
def test_host_variants() -> None:
    assert host_variants(HOST) == ["db-prod-01", "db-prod-01.corp"]
    assert host_variants("db.corp.internal") == ["db.corp"]  # generic 'db' skipped
    assert host_variants("https://grafana.corp.internal:3000/d/x") == [
        "grafana",
        "grafana.corp",
        "grafana.corp.internal",
    ]
    assert host_variants("10.0.0.5") == []
    assert host_variants("not a host") == []


def test_scrub_variants_hides_short_names(tmp_path: Path) -> None:
    for flag, expected in ((True, "restart [HOST_1] now"), (False, "restart db-prod-01 now")):
        s = HandoffStore(tmp_path / f"v{flag}.db", scrub_variants=flag)
        s.upsert_task(task_id="t", goal="g", goal_tier=None, status=None, actor="local")
        add(s, HOST, "local_only")
        add(s, "restart db-prod-01 now")
        assert s.render("t", "cloud")["verified_facts"][1]["value"] == expected
        # Local side always sees the real text.
        assert s.render("t", "local")["verified_facts"][1]["value"] == "restart db-prod-01 now"


# ---------------------------------------------------------------- encryption at rest (#9)
def _raw_bytes(db: Path) -> bytes:
    return b"".join(p.read_bytes() for p in db.parent.glob(db.name + "*"))


def test_encrypted_db_holds_no_plaintext_and_round_trips(tmp_path: Path) -> None:
    key = Fernet.generate_key().decode()
    db = tmp_path / "enc.db"
    s = HandoffStore(db, cipher=FernetCipher(key))
    s.upsert_task(task_id="t", goal="Fix billing-api", goal_tier=None, status=None, actor="local")
    add(s, HOST, "local_only")
    add(s, f"p99 on {HOST}")
    add(s, "rotate sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123")
    s.db.close()
    raw = _raw_bytes(db)
    for plaintext in (HOST, "billing-api", "sk-ant-api03", "rotate"):
        assert plaintext.encode() not in raw, plaintext
    conn = sqlite3.connect(db)
    digest = conn.execute("SELECT value_hash FROM token_map").fetchone()[0]
    conn.close()
    assert digest != PlainCipher().digest(HOST)  # keyed HMAC, not a guessable SHA-256

    reopened = HandoffStore(db, cipher=FernetCipher(key))
    local = reopened.render("t", "local")
    assert local["goal"] == "Fix billing-api"
    assert [f["value"] for f in local["verified_facts"]][:2] == [HOST, f"p99 on {HOST}"]
    cloud = reopened.render("t", "cloud")
    assert cloud["verified_facts"][1]["value"] == "p99 on [HOST_1]"
    assert reopened.resolve("[HOST_1]")["value"] == HOST  # type: ignore[index]
    again = add(reopened, HOST, "local_only")
    assert again["created"] is False  # dedupe works on ciphertext via the HMAC digest


def test_encryption_mode_mismatch_and_wrong_key_are_refused(tmp_path: Path) -> None:
    enc, plain = tmp_path / "enc.db", tmp_path / "plain.db"
    HandoffStore(enc, cipher=FernetCipher(Fernet.generate_key().decode())).db.close()
    with pytest.raises(CipherError, match="wrong HANDOFF_KEY"):
        HandoffStore(enc, cipher=FernetCipher(Fernet.generate_key().decode()))
    with pytest.raises(CipherError, match="set HANDOFF_KEY to the key it was created with"):
        HandoffStore(enc)
    p = HandoffStore(plain)
    p.upsert_task(task_id="t", goal="g", goal_tier=None, status=None, actor="local")
    p.db.close()
    with pytest.raises(CipherError, match="encryption='none'; unset HANDOFF_KEY"):
        HandoffStore(plain, cipher=FernetCipher(Fernet.generate_key().decode()))
    with pytest.raises(CipherError, match="Fernet key"):
        FernetCipher("not-a-key")


def test_v01_database_is_migrated(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, goal TEXT NOT NULL, goal_tier TEXT NOT NULL,
            goal_token TEXT, status TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL,
            updated_at REAL NOT NULL, updated_by TEXT);
        CREATE TABLE task_items (item_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
            section TEXT NOT NULL, value TEXT NOT NULL, tier TEXT NOT NULL, kind TEXT, label TEXT,
            token TEXT, source TEXT, created_at REAL NOT NULL, UNIQUE (task_id, section, value));
        INSERT INTO tasks VALUES ('t', 'old goal', 'public', NULL, 'open', 1, 1, 'local');
        INSERT INTO task_items (task_id, section, value, tier, created_at)
            VALUES ('t', 'next_steps', 'old step', 'public', 1);
        """
    )
    conn.commit()
    conn.close()
    with pytest.raises(CipherError, match="already holds unencrypted data"):
        HandoffStore(db, cipher=FernetCipher(Fernet.generate_key().decode()))
    s = HandoffStore(db)
    again = add(s, "old step", section="next_steps")
    assert again["created"] is False  # backfilled digest lets dedupe find the v0.1 row
    assert s.render("t", "local")["next_steps"][0]["value"] == "old step"


# ---------------------------------------------------------------- end to end over stdio
@asynccontextmanager
async def handoff(db: Path, mode: str, env: dict[str, str]) -> AsyncIterator[ClientSession]:
    params = StdioServerParameters(
        command=PY,
        args=["-m", "mcp_suite.servers.privacy_handoff", "--mode", mode, "--db", str(db)],
        cwd=str(ROOT),
        env={**get_default_environment(), **env},
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        yield session


async def test_e2e_encrypted_handoff_scan_and_remove(tmp_path: Path) -> None:
    db = tmp_path / "e2e.db"
    env = {"HANDOFF_KEY": Fernet.generate_key().decode(), "HANDOFF_SCRUB_VARIANTS": "1"}
    async with handoff(db, "local", env) as local:
        await local.call_tool("create_or_update_task", {"task_id": "inc", "goal": "Fix it"})
        await local.call_tool(
            "add_task_fact",
            {"task_id": "inc", "section": "verified_facts", "value": HOST, "tier": "local_only"},
        )
        await local.call_tool(
            "add_task_fact",
            {"task_id": "inc", "section": "next_steps", "value": "bounce db-prod-01"},
        )
    async with handoff(db, "cloud", env) as cloud:
        names = {t.name for t in (await cloud.list_tools()).tools}
        assert "remove_task_fact" in names and "resolve_token" not in names
        leak = await cloud.call_tool(
            "add_task_fact",
            {"task_id": "inc", "section": "verified_facts", "value": "pager: bob@example.com"},
        )
        assert leak.structured_content["tier_auto_upgraded"] is True
        goal = await cloud.call_tool(
            "create_or_update_task", {"goal": "rotate key AKIAIOSFODNN7EXAMPLE"}
        )
        assert goal.structured_content["goal_tier_auto_upgraded"] is True
        state = await cloud.call_tool("get_handoff_state", {"task_id": "inc"})
        dump = full_dump(state)
        for secret in (HOST, "db-prod-01", "bob@example.com"):
            assert secret not in dump, secret
        assert state.structured_content["next_steps"][0]["value"] == "bounce [HOST_1]"
        removed = await cloud.call_tool("remove_task_fact", {"task_id": "inc", "item_id": 1})
        assert removed.structured_content["value"] == "[HOST_1]"
        missing = await cloud.call_tool("remove_task_fact", {"task_id": "inc", "item_id": 99})
        assert missing.is_error and "No item 99" in text_of(missing)
    assert HOST.encode() not in _raw_bytes(db)


def test_cli_refuses_wrong_key(tmp_path: Path) -> None:
    db = tmp_path / "k.db"
    HandoffStore(db, cipher=FernetCipher(Fernet.generate_key().decode())).db.close()
    env = {**get_default_environment(), "HANDOFF_KEY": Fernet.generate_key().decode()}
    done = subprocess.run(
        [PY, "-m", "mcp_suite.servers.privacy_handoff", "--db", str(db)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 2 and b"wrong HANDOFF_KEY" in done.stderr and done.stdout == b""
