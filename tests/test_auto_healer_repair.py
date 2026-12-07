"""Unit tests: deterministic argument repair and error compression (no subprocesses)."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from pydantic import BaseModel, ValidationError

from mcp_suite.servers.auto_healer.errors import compress_error, hint_from_validation_error
from mcp_suite.servers.auto_healer.repair import heal_arguments, match_name

SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "limit": {"type": "integer"},
        "include_archived": {"type": "boolean"},
        "min_score": {"type": "number"},
        "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "status": {"type": "string", "enum": ["open", "closed", "in_progress"]},
    },
    "required": ["query"],
}


def kinds(result: Any) -> list[str]:
    return [r.kind for r in result.repairs]


# ---------------------------------------------------------------- key matching
@pytest.mark.parametrize(
    ("given", "candidates", "expected"),
    [
        ("filepath", ["path", "max_lines"], "path"),  # containment
        ("filePath", ["file_path", "mode"], "file_path"),  # normalized equality
        ("qeury", ["query", "limit"], "query"),  # difflib
        ("lmit", ["query", "limit"], "limit"),
        ("include-archived", ["include_archived"], "include_archived"),
        ("zzz", ["query", "limit"], None),  # nothing plausible
        ("nam", ["name", "names"], None),  # ambiguous containment -> refuse
        ("", ["query"], None),
    ],
)
def test_match_name(given: str, candidates: list[str], expected: str | None) -> None:
    assert match_name(given, candidates) == expected


def test_fuzzy_key_repair_renames_to_schema_property() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
    result = heal_arguments({"filepath": "/etc/hosts"}, schema)
    assert result.arguments == {"path": "/etc/hosts"}
    assert result.repairs[0].kind == "key_rename"
    assert result.repairs[0].detail == "filepath -> path"


def test_existing_key_is_not_overwritten_by_fuzzy_match() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    result = heal_arguments({"path": "/a", "filepath": "/b"}, schema)
    assert result.arguments["path"] == "/a"
    assert result.arguments["filepath"] == "/b"  # kept: additionalProperties not false


def test_unknown_key_dropped_only_when_additional_properties_false() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": False,
    }
    result = heal_arguments({"a": "x", "totally_unrelated": 1}, schema)
    assert result.arguments == {"a": "x"}
    assert kinds(result) == ["key_drop"]


# ---------------------------------------------------------------- type coercion
@pytest.mark.parametrize(
    ("field", "given", "expected"),
    [
        ("limit", "50", 50),
        ("limit", " 7 ", 7),
        ("limit", "3.0", 3),
        ("limit", 5.0, 5),
        ("min_score", "3.14", 3.14),
        ("min_score", "2", 2),
        ("min_score", "1e-3", 0.001),
        ("include_archived", "true", True),
        ("include_archived", "False", False),
        ("include_archived", "yes", True),
        ("include_archived", "0", False),
        ("include_archived", 1, True),
        ("query", 42, "42"),
        ("tags", '["a", "b"]', ["a", "b"]),
        ("tags", "urgent", ["urgent"]),
    ],
)
def test_type_coercion(field: str, given: Any, expected: Any) -> None:
    result = heal_arguments({"query": "q", field: given}, SEARCH_SCHEMA)
    assert result.arguments[field] == expected
    assert type(result.arguments[field]) is type(expected)
    assert result.healed


def test_uncoercible_values_are_left_for_validation() -> None:
    result = heal_arguments({"query": "q", "limit": "fifty", "min_score": "nan"}, SEARCH_SCHEMA)
    assert result.arguments["limit"] == "fifty"
    assert result.arguments["min_score"] == "nan"
    assert not result.healed


def test_bool_is_never_treated_as_integer() -> None:
    result = heal_arguments({"query": "q", "limit": True}, SEARCH_SCHEMA)
    assert result.arguments["limit"] is True  # not silently turned into 1


def test_clean_arguments_produce_no_repairs() -> None:
    args = {"query": "q", "limit": 5, "include_archived": False, "tags": None}
    result = heal_arguments(args, SEARCH_SCHEMA)
    assert result.arguments == args
    assert result.repairs == []


# ---------------------------------------------------------------- enums
@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("CLOSED", "closed"),
        (" Open ", "open"),
        ("In Progress", "in_progress"),
        ("in-progress", "in_progress"),
    ],
)
def test_enum_case_normalization(given: str, expected: str) -> None:
    result = heal_arguments({"query": "q", "status": given}, SEARCH_SCHEMA)
    assert result.arguments["status"] == expected
    assert kinds(result) == ["enum_normalize"]


def test_unknown_enum_value_is_not_guessed() -> None:
    result = heal_arguments({"query": "q", "status": "active"}, SEARCH_SCHEMA)
    assert result.arguments["status"] == "active"


# ---------------------------------------------------------------- pydantic-style schemas
def test_nested_refs_and_defs_like_pydantic_generates() -> None:
    schema = {
        "$defs": {
            "Level": {"enum": ["low", "high"], "type": "string"},
            "Filter": {
                "type": "object",
                "properties": {"level": {"$ref": "#/$defs/Level"}, "max": {"type": "integer"}},
            },
        },
        "type": "object",
        "properties": {
            "filter": {"$ref": "#/$defs/Filter"},
            "ids": {"type": "array", "items": {"type": "integer"}},
        },
    }
    result = heal_arguments({"filter": {"Level": "HIGH", "max": "9"}, "ids": ["1", 2, "3"]}, schema)
    assert result.arguments == {"filter": {"level": "high", "max": 9}, "ids": [1, 2, 3]}
    assert {r.path for r in result.repairs} >= {
        "filter.Level",
        "filter.level",
        "filter.max",
        "ids[0]",
        "ids[2]",
    }


def test_json_encoded_object_parameter() -> None:
    schema = {
        "type": "object",
        "properties": {"opts": {"type": "object", "properties": {"n": {"type": "integer"}}}},
    }
    result = heal_arguments({"opts": '{"n": "4"}'}, schema)
    assert result.arguments == {"opts": {"n": 4}}
    assert kinds(result) == ["json_parse", "type_coerce"]


def test_healing_is_deterministic() -> None:
    args = {"qeury": "x", "limit": "5", "tags": "a", "status": "OPEN"}
    first = heal_arguments(args, SEARCH_SCHEMA)
    second = heal_arguments(args, SEARCH_SCHEMA)
    assert first.arguments == second.arguments
    assert first.repairs == second.repairs
    assert args == {"qeury": "x", "limit": "5", "tags": "a", "status": "OPEN"}  # input untouched


# ---------------------------------------------------------------- error compression
class _Ticket(BaseModel):
    ticket_id: int
    status: Literal["open", "closed"]


def _pydantic_error(**data: Any) -> str:
    try:
        _Ticket(**data)
    except ValidationError as exc:
        return f"Error executing tool set_status: {exc}"
    raise AssertionError("expected a validation error")


def test_compress_pydantic_literal_error() -> None:
    raw = _pydantic_error(ticket_id=1, status="active")
    assert "\n" in raw and len(raw) > 150
    assert (
        compress_error(raw)
        == "Invalid arg 'status': expected one of ['open', 'closed'], got 'active'"
    )


def test_compress_pydantic_multiple_errors_on_one_line() -> None:
    hint = compress_error(_pydantic_error(ticket_id="abc"))
    assert "\n" not in hint
    assert "Invalid arg 'ticket_id': Input should be a valid integer" in hint
    assert "got 'abc'" in hint
    assert "Missing required arg 'status'" in hint


def test_compress_python_traceback_to_final_exception() -> None:
    raw = (
        "Error executing tool connect_db: Traceback (most recent call last):\n"
        '  File "/srv/app.py", line 10, in _connect\n    _load_config(name)\n'
        "KeyError: \"config section 'prod' not found\"\n\n"
        "During handling of the above exception, another exception occurred:\n\n"
        "Traceback (most recent call last):\n"
        '  File "/srv/app.py", line 20, in connect_db\n    _connect(name)\n'
        "ConnectionError: could not connect to database 'prod': missing config\n"
    )
    assert (
        compress_error(raw)
        == "ConnectionError: could not connect to database 'prod': missing config"
    )


def test_compress_generic_and_empty_messages() -> None:
    assert compress_error("Error executing tool x: disk full\nmore detail") == "disk full"
    assert compress_error("") == "Tool failed without an error message"
    assert len(compress_error("x" * 5000)) <= 300


def _first_error(schema: dict[str, Any], instance: Any) -> str:
    error = best_match(Draft202012Validator(schema).iter_errors(instance))
    assert error is not None
    return hint_from_validation_error(error, schema)


def test_hint_from_jsonschema_errors() -> None:
    assert _first_error(SEARCH_SCHEMA, {"query": "q", "status": "active"}) == (
        "Invalid arg 'status': expected one of ['open', 'closed', 'in_progress'], got 'active'"
    )
    assert _first_error(SEARCH_SCHEMA, {}) == "Missing required arg 'query'"
    assert _first_error(SEARCH_SCHEMA, {"query": "q", "limit": "x"}) == (
        "Invalid arg 'limit': expected integer, got str 'x'"
    )
    strict = {"type": "object", "properties": {"a": {}}, "additionalProperties": False}
    assert "allowed args: ['a']" in _first_error(strict, {"b": 1})
