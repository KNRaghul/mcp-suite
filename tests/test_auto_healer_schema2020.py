"""auto_healer v0.3: JSON Schema 2020-12 keywords, tagged unions, and property-based invariants."""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from mcp_suite.servers.auto_healer.errors import hint_from_validation_error
from mcp_suite.servers.auto_healer.repair import heal_arguments

SHAPES: dict[str, Any] = {
    "type": "object",
    "properties": {
        "shape": {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {"kind": {"const": "circle"}, "radius": {"type": "number"}},
                    "required": ["kind", "radius"],
                },
                {
                    "type": "object",
                    "properties": {"kind": {"const": "square"}, "side": {"type": "integer"}},
                    "required": ["kind", "side"],
                },
                {
                    "type": "object",
                    "properties": {"kind": {"enum": ["label"]}, "text": {"type": "string"}},
                    "required": ["kind", "text"],
                },
            ]
        }
    },
    "required": ["shape"],
}

POINT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "point": {
            "type": "array",
            "prefixItems": [{"type": "number"}, {"type": "number"}, {"type": "string"}],
            "items": {"type": "boolean"},
        }
    },
}


def kinds(result: Any) -> list[str]:
    return [r.kind for r in result.repairs]


def is_valid(schema: dict[str, Any], args: dict[str, Any]) -> bool:
    return bool(Draft202012Validator(schema).is_valid(args))


# ------------------------------------------------------------ tagged unions
def test_discriminator_routes_to_the_tagged_branch_not_the_first() -> None:
    # Without discriminator routing the first (circle) branch would win: wrong repairs.
    res = heal_arguments({"shape": {"kind": "square", "sid": "4"}}, SHAPES)
    assert res.arguments == {"shape": {"kind": "square", "side": 4}}
    assert kinds(res) == ["key_rename", "type_coerce"]
    assert is_valid(SHAPES, res.arguments)


def test_discriminator_value_is_case_normalized() -> None:
    res = heal_arguments({"shape": {"kind": "Circle", "radius": "1.5"}}, SHAPES)
    assert res.arguments == {"shape": {"kind": "circle", "radius": 1.5}}
    assert kinds(res) == ["enum_normalize", "type_coerce"]


def test_single_value_enum_counts_as_a_tag() -> None:
    res = heal_arguments({"shape": {"kind": "label", "txt": "hi"}}, SHAPES)
    assert res.arguments == {"shape": {"kind": "label", "text": "hi"}}


def test_unknown_tag_falls_back_without_guessing() -> None:
    res = heal_arguments({"shape": {"kind": "hexagon", "side": 3}}, SHAPES)
    assert res.arguments["shape"]["kind"] == "hexagon"  # never invented
    assert not is_valid(SHAPES, res.arguments)


def test_input_arguments_are_not_mutated() -> None:
    original = {"shape": {"kind": "SQUARE", "side": "2"}}
    heal_arguments(original, SHAPES)
    assert original == {"shape": {"kind": "SQUARE", "side": "2"}}


def test_union_without_shared_tag_keeps_old_behaviour() -> None:
    schema = {
        "type": "object",
        "properties": {"v": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
    }
    assert heal_arguments({"v": "7"}, schema).arguments == {"v": 7}


# ------------------------------------------------------------ prefixItems
def test_prefix_items_are_healed_position_by_position() -> None:
    res = heal_arguments({"point": ["1.5", "2", 3, "true", "false"]}, POINT)
    assert res.arguments == {"point": [1.5, 2, "3", True, False]}
    assert [r.path for r in res.repairs] == [
        "point[0]",
        "point[1]",
        "point[2]",
        "point[3]",
        "point[4]",
    ]
    assert is_valid(POINT, res.arguments)


def test_prefix_items_without_items_leave_extra_positions_alone() -> None:
    schema = {
        "type": "object",
        "properties": {"pair": {"prefixItems": [{"type": "integer"}, {"type": "string"}]}},
    }
    res = heal_arguments({"pair": ["1", 2, "extra"]}, schema)
    assert res.arguments == {"pair": [1, "2", "extra"]}


def test_stringified_tuple_is_parsed_then_healed() -> None:
    res = heal_arguments({"point": '["4", 5, "x"]'}, POINT)
    assert res.arguments == {"point": [4, 5, "x"]}
    assert kinds(res)[0] == "json_parse"


# ------------------------------------------------------------ dependentRequired
DEPENDENT: dict[str, Any] = {
    "type": "object",
    "properties": {"card": {"type": "string"}, "billing_zip": {"type": "string"}},
    "dependentRequired": {"card": ["billing_zip"]},
}


def test_dependent_required_is_never_invented_but_gets_a_clear_hint() -> None:
    res = heal_arguments({"card": "4242"}, DEPENDENT)
    assert res.arguments == {"card": "4242"} and not res.repairs
    error = best_match(Draft202012Validator(DEPENDENT).iter_errors(res.arguments))
    assert error is not None
    assert hint_from_validation_error(error, DEPENDENT) == (
        "Missing required arg 'billing_zip' (needed when 'card' is given)"
    )


def test_dependent_required_key_typo_is_still_repaired() -> None:
    res = heal_arguments({"card": "4242", "billingZip": "600001"}, DEPENDENT)
    assert res.arguments == {"card": "4242", "billing_zip": "600001"}
    assert is_valid(DEPENDENT, res.arguments)


# ------------------------------------------------------------ property-based invariants
# Property names whose normalized forms are all distinct, so case/separator variants are
# unambiguous; enum values likewise.
NAMES = ["query", "limit", "min_score", "is_active", "status", "tags", "owner_name", "max_depth"]
ENUM = ["open", "closed", "in_progress", "blocked"]
KINDS = ["string", "integer", "number", "boolean", "enum", "array", "object"]

finite = st.floats(allow_nan=False, allow_infinity=False, width=32)
text = st.text(alphabet="abcxyz -_", max_size=8)


def _schema_for(kind: str) -> dict[str, Any]:
    if kind == "enum":
        return {"type": "string", "enum": ENUM}
    if kind == "array":
        return {"type": "array", "items": {"type": "string"}}
    if kind == "object":
        return {
            "type": "object",
            "properties": {"depth": {"type": "integer"}, "label": {"type": "string"}},
        }
    return {"type": kind}


def _value_for(kind: str) -> st.SearchStrategy[Any]:
    return {
        "string": text,
        "integer": st.integers(-(10**6), 10**6),
        "number": finite,
        "boolean": st.booleans(),
        "enum": st.sampled_from(ENUM),
        "array": st.lists(text, max_size=3),
        "object": st.fixed_dictionaries({}, optional={"depth": st.integers(0, 50), "label": text}),
    }[kind]


@st.composite
def schema_and_valid_args(draw: st.DrawFn) -> tuple[dict[str, Any], dict[str, Any]]:
    names = draw(st.lists(st.sampled_from(NAMES), min_size=1, max_size=6, unique=True))
    spec = {name: draw(st.sampled_from(KINDS)) for name in names}
    schema = {
        "type": "object",
        "properties": {n: _schema_for(k) for n, k in spec.items()},
        "required": [n for n in names if draw(st.booleans())],
        "additionalProperties": False,
    }
    args = {n: draw(_value_for(k)) for n, k in spec.items()}
    return schema, args


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(p.capitalize() for p in rest)


def _corrupt(kind: str, value: Any) -> Any:
    """A mistake an LLM makes that the healer must undo exactly."""
    if kind in ("integer", "number"):
        return str(value)
    if kind == "boolean":
        return "true" if value else "false"
    if kind == "enum":
        return value.upper()
    if kind == "array" and len(value) == 1:
        return value[0]
    if kind == "object":
        return {k: str(v) if k == "depth" else v for k, v in value.items()}
    return value


@settings(max_examples=300, deadline=None)
@given(schema_and_valid_args())
def test_property_valid_arguments_come_back_unchanged(
    case: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    schema, args = case
    assert is_valid(schema, args)
    res = heal_arguments(args, schema)
    assert res.arguments == args
    assert res.repairs == []


@settings(max_examples=300, deadline=None)
@given(schema_and_valid_args(), st.data())
def test_property_healed_output_validates_and_restores_the_original(
    case: tuple[dict[str, Any], dict[str, Any]], data: st.DataObject
) -> None:
    schema, args = case
    corrupted: dict[str, Any] = {}
    for name, value in args.items():
        kind = next(k for k in KINDS if _schema_for(k) == schema["properties"][name])
        key = data.draw(st.sampled_from([name, _camel(name), name.upper()]))
        corrupted[key] = _corrupt(kind, value)
    res = heal_arguments(corrupted, schema)
    assert is_valid(schema, res.arguments), (corrupted, res.arguments)
    assert res.arguments == args
