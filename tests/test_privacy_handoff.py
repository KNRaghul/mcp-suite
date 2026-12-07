"""Privacy handoff: store-level unit tests + end-to-end cloud/local handoff over real stdio."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from mcp_suite.servers.privacy_handoff.store import (
    HandoffError,
    HandoffStore,
    detect_kind,
    sanitize_kind,
)
from tests.conftest import full_dump, stdio_session, text_of

SECRETS = {
    "host": "db-prod-01.corp.internal",
    "password": "hunter2-Sup3rS3cret",
    "table": "billing.customer_payments",
    "email": "alice.ops@example-corp.com",
    "goal": "Rotate creds for the Acme Payments cluster",
}


# ---------------------------------------------------------------- unit: store
@pytest.fixture
def store(tmp_path: Path) -> HandoffStore:
    return HandoffStore(tmp_path / "h.db")


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("db-prod-01.corp.internal", "HOST"),
        ("10.0.4.17", "HOST"),
        ("10.0.4.17:5432", "HOST"),
        ("alice@example.com", "EMAIL"),
        ("https://vault.internal/v1/kv", "URL"),
        ("billing.customer_payments", "TABLE"),
        ("/etc/secrets/key.pem", "PATH"),
        ("hunter2", "SECRET"),
    ],
)
def test_detect_kind(value: str, kind: str) -> None:
    assert detect_kind(value) == kind


def test_sanitize_kind() -> None:
    assert sanitize_kind("api key", "x") == "API_KEY"
    assert sanitize_kind("123", "10.0.0.1") == "HOST"  # unusable label -> auto-detect
    assert sanitize_kind("table", "x") == "TABLE"


def test_tokens_are_deterministic_and_stable_across_tasks_and_reopen(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    s1 = HandoffStore(db)
    s1.upsert_task(task_id="a", goal="g", goal_tier=None, status=None, actor="local")
    s1.upsert_task(task_id="b", goal="g", goal_tier=None, status=None, actor="local")
    t1 = s1.add_item(
        task_id="a",
        section="verified_facts",
        value="10.0.0.1",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    t2 = s1.add_item(
        task_id="b",
        section="next_steps",
        value="10.0.0.1",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    t3 = s1.add_item(
        task_id="a",
        section="verified_facts",
        value="10.0.0.2",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    assert t1["token"] == t2["token"] == "[HOST_1]"
    assert t3["token"] == "[HOST_2]"
    s1.db.close()

    s2 = HandoffStore(db)  # a second process / restart sees the same mapping
    again = s2.add_item(
        task_id="b",
        section="verified_facts",
        value="10.0.0.2",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    fresh = s2.add_item(
        task_id="b",
        section="verified_facts",
        value="10.0.0.3",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    assert again["token"] == "[HOST_2]"
    assert fresh["token"] == "[HOST_3]"
    assert s2.resolve("[HOST_3]")["value"] == "10.0.0.3"  # type: ignore[index]


def test_scrub_is_case_insensitive_and_respects_short_value_boundaries(store: HandoffStore) -> None:
    store.upsert_task(task_id="t", goal="g", goal_tier=None, status=None, actor="local")
    store.add_item(
        task_id="t",
        section="verified_facts",
        value="Db-Prod-01.Corp.Internal",
        tier="local_only",
        kind=None,
        label=None,
        actor="local",
    )
    store.add_item(
        task_id="t",
        section="verified_facts",
        value="abc",
        tier="local_only",
        kind="secret",
        label=None,
        actor="local",
    )
    assert store.scrub("ssh DB-PROD-01.CORP.INTERNAL now") == "ssh [HOST_1] now"
    assert store.scrub("xxdb-prod-01.corp.internalyy") == "xx[HOST_1]yy"  # long: anywhere
    assert store.scrub("key abc here") == "key [SECRET_1] here"  # short: word-bounded
    assert store.scrub("abcdef alphabet") == "abcdef alphabet"


def test_tiers_only_tighten(store: HandoffStore) -> None:
    store.upsert_task(task_id="t", goal="g", goal_tier=None, status=None, actor="local")
    up = store.add_item(
        task_id="t",
        section="verified_facts",
        value="v1",
        tier="public",
        kind=None,
        label=None,
        actor="cloud",
    )
    assert up["tier"] == "public" and up["token"] is None
    tightened = store.add_item(
        task_id="t",
        section="verified_facts",
        value="v1",
        tier="local_only",
        kind="secret",
        label=None,
        actor="local",
    )
    assert tightened == {
        "item_id": up["item_id"],
        "created": False,
        "tier": "local_only",
        "tier_kept_stricter": False,
        "tier_auto_upgraded": False,
        "upgrade_reason": None,
        "token": "[SECRET_1]",
    }
    loosen = store.add_item(
        task_id="t",
        section="verified_facts",
        value="v1",
        tier="public",
        kind=None,
        label=None,
        actor="cloud",
    )
    assert loosen["tier"] == "local_only" and loosen["tier_kept_stricter"] is True


def test_local_only_goal_cannot_be_silently_downgraded(store: HandoffStore) -> None:
    store.upsert_task(
        task_id="t", goal="secret goal", goal_tier="local_only", status=None, actor="local"
    )
    with pytest.raises(HandoffError, match="downgrade"):
        store.upsert_task(task_id="t", goal=None, goal_tier="public", status=None, actor="cloud")
    assert store.render("t", "cloud")["goal"] == "[GOAL_1]"


def test_caller_errors(store: HandoffStore) -> None:
    with pytest.raises(HandoffError, match="needs a non-empty 'goal'"):
        store.upsert_task(task_id="new", goal=None, goal_tier=None, status=None, actor="cloud")
    with pytest.raises(HandoffError, match="Invalid task_id"):
        store.upsert_task(task_id="bad id!", goal="g", goal_tier=None, status=None, actor="cloud")
    with pytest.raises(HandoffError, match="Unknown task_id"):
        store.add_item(
            task_id="missing",
            section="next_steps",
            value="x",
            tier="public",
            kind=None,
            label=None,
            actor="cloud",
        )
    with pytest.raises(HandoffError, match="Unknown task_id"):
        store.render("missing", "local")


# ---------------------------------------------------------------- e2e: two real processes
def _args(mode: str, db: Path) -> list[str]:
    return ["-m", "mcp_suite.servers.privacy_handoff", "--mode", mode, "--db", str(db)]


def _assert_no_leak(blob: str) -> None:
    lowered = blob.lower()
    for name, secret in SECRETS.items():
        assert secret.lower() not in lowered, f"{name} leaked to cloud: {secret!r}"


async def test_end_to_end_handoff_zero_leakage_and_rehydration(tmp_path: Path) -> None:
    db = tmp_path / "mcp_suite.shared.db"

    # 1. Local model (Ollama/Python side) records findings, some sensitive.
    async with stdio_session(_args("local", db)) as local:
        assert "resolve_token" in {t.name for t in (await local.list_tools()).tools}
        await local.call_tool(
            "create_or_update_task", {"task_id": "inc-42", "goal": "Fix payment timeouts"}
        )
        await local.call_tool(
            "create_or_update_task",
            {"task_id": "inc-43", "goal": SECRETS["goal"], "goal_tier": "local_only"},
        )
        facts = [
            ("verified_facts", SECRETS["host"], "local_only", None, "primary DB host"),
            (
                "verified_facts",
                SECRETS["password"],
                "local_only",
                "secret",
                "service account password",
            ),
            ("verified_facts", SECRETS["table"], "local_only", None, None),
            ("verified_facts", SECRETS["email"], "local_only", None, "on-call owner"),
            # Public text that *contains* secrets (mixed case) must still be scrubbed for cloud.
            (
                "verified_facts",
                f"p99 latency 4.2s on {SECRETS['host'].upper()} when {SECRETS['table']} is locked",
                "public",
                None,
                None,
            ),
            ("rejected_hypotheses", "Network partition between AZs", "public", None, None),
            ("git_diff_refs", "a1b2c3d: raise pool size to 50", "public", None, None),
        ]
        for section, value, tier, kind, label in facts:
            r = await local.call_tool(
                "add_task_fact",
                {
                    "task_id": "inc-42",
                    "section": section,
                    "value": value,
                    "tier": tier,
                    "kind": kind,
                    "label": label,
                },
            )
            assert not r.is_error, text_of(r)

    # 2. Cloud model (Claude side) reads: zero plaintext leakage anywhere in the responses.
    async with stdio_session(_args("cloud", db)) as cloud:
        tool_names = {t.name for t in (await cloud.list_tools()).tools}
        assert "resolve_token" not in tool_names

        state1 = await cloud.call_tool("get_handoff_state", {"task_id": "inc-42"})
        listing = await cloud.call_tool("list_tasks", {})
        state43 = await cloud.call_tool("get_handoff_state", {"task_id": "inc-43"})
        for result in (state1, listing, state43):
            assert not result.is_error
            _assert_no_leak(full_dump(result))

        env = state1.structured_content
        assert env is not None
        values = [f["value"] for f in env["verified_facts"]]
        assert values[:4] == ["[HOST_1]", "[SECRET_1]", "[TABLE_1]", "[EMAIL_1]"]
        assert values[4] == "p99 latency 4.2s on [HOST_1] when [TABLE_1] is locked"
        assert env["verified_facts"][0]["label"] == "primary DB host"
        assert env["rejected_hypotheses"][0]["value"] == "Network partition between AZs"
        assert set(env["redaction"]["tokens_in_view"]) == {
            "[HOST_1]",
            "[SECRET_1]",
            "[TABLE_1]",
            "[EMAIL_1]",
        }
        assert state43.structured_content["goal"] == "[GOAL_1]"

        # Token stability: a second read is byte-identical in its token assignments.
        state2 = await cloud.call_tool("get_handoff_state", {"task_id": "inc-42"})
        assert [f["value"] for f in state2.structured_content["verified_facts"]] == values

        # Cloud plans next steps by referring to tokens; echo is scrubbed too.
        echo = await cloud.call_tool(
            "add_task_fact",
            {
                "task_id": "inc-42",
                "section": "next_steps",
                "value": "Restart pgbouncer on [HOST_1] and vacuum [TABLE_1]",
            },
        )
        _assert_no_leak(full_dump(echo))
        # resolve_token is not callable from the cloud side.
        denied = await cloud.call_tool("resolve_token", {"token": "[SECRET_1]"})
        assert denied.is_error
        _assert_no_leak(full_dump(denied))

    # 3. Local model picks the task back up: full re-hydration, including cloud-written steps.
    async with stdio_session(_args("local", db)) as local:
        state = await local.call_tool("get_handoff_state", {"task_id": "inc-42"})
        env = state.structured_content
        assert env is not None
        local_values = [f["value"] for f in env["verified_facts"]]
        assert local_values[:4] == [
            SECRETS["host"],
            SECRETS["password"],
            SECRETS["table"],
            SECRETS["email"],
        ]
        assert env["verified_facts"][0]["token"] == "[HOST_1]"
        assert (
            env["next_steps"][0]["value"]
            == f"Restart pgbouncer on {SECRETS['host']} and vacuum {SECRETS['table']}"
        )
        assert env["next_steps"][0]["source"] == "cloud"
        assert "redaction" not in env
        assert not re.search(
            r"\[(HOST|SECRET|TABLE|EMAIL)_\d+\]",
            json.dumps([f["value"] for f in env["verified_facts"]]),
        )

        resolved = await local.call_tool("resolve_token", {"token": "[SECRET_1]"})
        assert resolved.structured_content["value"] == SECRETS["password"]
        goal = await local.call_tool("get_handoff_state", {"task_id": "inc-43"})
        assert goal.structured_content["goal"] == SECRETS["goal"]


async def test_tool_errors_are_clean(tmp_path: Path) -> None:
    async with stdio_session(_args("cloud", tmp_path / "x.db")) as cloud:
        r = await cloud.call_tool("get_handoff_state", {"task_id": "nope"})
        assert r.is_error and "Unknown task_id 'nope'" in text_of(r)
        r = await cloud.call_tool(
            "add_task_fact", {"task_id": "nope", "section": "bogus", "value": "x"}
        )
        assert r.is_error
