"""Deterministic argument repair against a tool's JSON Schema.

Given the arguments a (often small, local) model produced and the target tool's
`inputSchema`, `heal_arguments` returns repaired arguments plus an audit trail.
Every rule is deterministic: the same input always yields the same output.

Repairs, in order:
1. Key repair — unknown keys are mapped onto unclaimed schema properties by
   normalized equality (``filePath`` -> ``file_path``), unique containment
   (``filepath`` -> ``path``), then difflib similarity above a cutoff (``qeury`` -> ``query``).
   Unknown keys with no match are dropped only when ``additionalProperties`` is false.
2. Type coercion — stringified primitives ("50", "true", "3.14"), integral floats,
   JSON-encoded arrays/objects, and scalar->[scalar] wrapping for array params.
3. Enum normalization — case/whitespace-insensitive matching onto declared enum values.

Nested objects/arrays are healed recursively; local ``$ref``/``$defs``, ``anyOf``,
``oneOf`` and ``allOf`` are understood, tagged unions are routed by their discriminator
(a property every branch pins with ``const``), and 2020-12 ``prefixItems`` tuples are
healed position by position.
"""

from __future__ import annotations

import difflib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_TRUE = {"true", "yes", "y", "on", "1"}
_FALSE = {"false", "no", "n", "off", "0"}
_MAX_REF_DEPTH = 32

Schema = dict[str, Any]


@dataclass(frozen=True)
class Repair:
    """One applied repair. `kind` is a stable machine label used for telemetry grouping."""

    kind: str
    path: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "path": self.path, "detail": self.detail}


@dataclass
class HealResult:
    """Repaired arguments and the list of repairs that produced them."""

    arguments: dict[str, Any]
    repairs: list[Repair] = field(default_factory=list)

    @property
    def healed(self) -> bool:
        return bool(self.repairs)


def normalize_key(key: str) -> str:
    """Lowercase and strip everything but letters and digits (`File_Path` -> `filepath`)."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def match_name(name: str, candidates: list[str], cutoff: float = 0.75) -> str | None:
    """Return the single candidate `name` most plausibly meant, or None if ambiguous.

    Used for both argument keys and tool names.
    """
    if not candidates:
        return None
    norm = normalize_key(name)
    if not norm:
        return None
    normed = {c: normalize_key(c) for c in candidates}

    exact = [c for c, n in normed.items() if n == norm]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None

    contained = [c for c, n in normed.items() if len(n) >= 3 and (n in norm or norm in n)]
    if len(contained) == 1:
        return contained[0]
    if len(contained) > 1:
        return None  # e.g. "nam" vs ["name", "names"]: refuse to guess

    scored = sorted(
        ((difflib.SequenceMatcher(None, norm, n).ratio(), c) for c, n in normed.items()),
        reverse=True,
    )
    best_score, best = scored[0]
    if best_score < cutoff:
        return None
    if len(scored) > 1 and scored[1][0] >= best_score - 0.05:
        return None  # two near-equal matches: refuse to guess
    return best


class _Healer:
    def __init__(self, root: Schema, cutoff: float) -> None:
        self.root = root
        self.cutoff = cutoff
        self.repairs: list[Repair] = []

    # ----- schema helpers -------------------------------------------------
    def resolve(self, schema: Any, depth: int = 0) -> Schema:
        """Follow local `$ref`s and merge `allOf` so callers see one concrete schema."""
        if not isinstance(schema, dict):
            return {}
        if depth > _MAX_REF_DEPTH:
            return {}
        ref = schema.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: Any = self.root
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    return {}
                target = target[part]
            merged = {**self.resolve(target, depth + 1)}
            merged.update({k: v for k, v in schema.items() if k != "$ref"})
            return merged
        if "allOf" in schema and isinstance(schema["allOf"], list):
            merged = {k: v for k, v in schema.items() if k != "allOf"}
            for sub in schema["allOf"]:
                resolved = self.resolve(sub, depth + 1)
                props = {**merged.get("properties", {}), **resolved.get("properties", {})}
                merged.update({k: v for k, v in resolved.items() if k != "properties"})
                if props:
                    merged["properties"] = props
            return merged
        return schema

    @staticmethod
    def types_of(schema: Schema) -> list[str]:
        declared = schema.get("type")
        if isinstance(declared, str):
            return [declared]
        if isinstance(declared, list):
            return [t for t in declared if isinstance(t, str)]
        if "properties" in schema:
            return ["object"]
        if "items" in schema or "prefixItems" in schema:
            return ["array"]
        return []

    @staticmethod
    def is_type(value: Any, json_type: str) -> bool:
        if json_type == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if json_type == "number":
            return isinstance(value, int | float) and not isinstance(value, bool)
        if json_type == "boolean":
            return isinstance(value, bool)
        if json_type == "string":
            return isinstance(value, str)
        if json_type == "array":
            return isinstance(value, list)
        if json_type == "object":
            return isinstance(value, dict)
        if json_type == "null":
            return value is None
        return True

    def shallow_ok(self, value: Any, schema: Schema) -> bool:
        """Cheap conformance check: type and enum only (full validation happens later)."""
        schema = self.resolve(schema)
        if "enum" in schema and value not in schema["enum"]:
            return False
        if "const" in schema and value != schema["const"]:
            return False
        types = self.types_of(schema)
        return not types or any(self.is_type(value, t) for t in types)

    # ----- healing --------------------------------------------------------
    def heal_object(self, obj: dict[str, Any], schema: Schema, path: str) -> dict[str, Any]:
        props: dict[str, Any] = schema.get("properties") or {}
        if not props:
            return obj
        result: dict[str, Any] = {k: v for k, v in obj.items() if k in props}
        for key in (k for k in obj if k not in props):
            target = match_name(key, [p for p in props if p not in result], self.cutoff)
            if target is not None:
                result[target] = obj[key]
                self.repairs.append(Repair("key_rename", path + key, f"{key} -> {target}"))
            elif schema.get("additionalProperties") is False:
                self.repairs.append(Repair("key_drop", path + key, f"dropped unknown key {key!r}"))
            else:
                result[key] = obj[key]
        for key, value in list(result.items()):
            if key in props:
                result[key] = self.heal_value(value, props[key], f"{path}{key}")
        return result

    def heal_value(self, value: Any, schema: Any, path: str) -> Any:
        schema = self.resolve(schema)
        if not schema:
            return value

        for combinator in ("anyOf", "oneOf"):
            branches = schema.get(combinator)
            if isinstance(branches, list) and branches:
                return self._heal_union(value, [self.resolve(b) for b in branches], path)

        if "enum" in schema:
            value = self._normalize_enum(value, schema["enum"], path)

        types = self.types_of(schema)
        if types and not any(self.is_type(value, t) for t in types):
            value = self._coerce(value, types, path)

        if isinstance(value, dict) and (not types or "object" in types):
            return self.heal_object(value, schema, path + ".")
        if isinstance(value, list):
            # 2020-12: `prefixItems` types positions 0..n-1, `items` covers the rest.
            prefix = schema.get("prefixItems")
            prefix = prefix if isinstance(prefix, list) else []
            rest = schema.get("items")
            if prefix or isinstance(rest, dict):
                return [
                    self.heal_value(v, prefix[i] if i < len(prefix) else rest, f"{path}[{i}]")
                    for i, v in enumerate(value)
                ]
        return value

    @staticmethod
    def _tag(schema: Schema, prop: str) -> Any:
        """The constant a branch requires for `prop` (`const` or a one-value `enum`)."""
        sub = (schema.get("properties") or {}).get(prop)
        if not isinstance(sub, dict):
            return None
        if "const" in sub:
            return sub["const"]
        enum = sub.get("enum")
        return enum[0] if isinstance(enum, list) and len(enum) == 1 else None

    def _discriminated_branch(
        self, value: dict[str, Any], branches: list[Schema], path: str
    ) -> tuple[Schema, dict[str, Any]] | None:
        """Pick the branch a tagged union's discriminator selects (e.g. `{"kind": "square"}`)."""
        props = set.intersection(*(set(b.get("properties") or {}) for b in branches))
        for prop in sorted(props):
            tags = [self._tag(b, prop) for b in branches]
            if None in tags or len(set(map(repr, tags))) != len(tags) or prop not in value:
                continue
            given = value[prop]
            if given in tags:
                return branches[tags.index(given)], value
            normalized = self._normalize_enum(given, tags, f"{path}.{prop}" if path else prop)
            if normalized in tags:
                return branches[tags.index(normalized)], {**value, prop: normalized}
        return None

    def _heal_union(self, value: Any, branches: list[Schema], path: str) -> Any:
        if isinstance(value, dict) and len(branches) > 1:
            chosen = self._discriminated_branch(value, branches, path)
            if chosen is not None:
                return self.heal_value(chosen[1], chosen[0], path)
        for branch in branches:
            if self.shallow_ok(value, branch):
                return self.heal_value(value, branch, path)
        for branch in branches:
            trial = _Healer(self.root, self.cutoff)
            healed = trial.heal_value(value, branch, path)
            if trial.repairs and self.shallow_ok(healed, branch):
                self.repairs.extend(trial.repairs)
                return healed
        return value

    def _normalize_enum(self, value: Any, enum: list[Any], path: str) -> Any:
        if value in enum:
            return value
        if isinstance(value, str):
            needle = value.strip().casefold()
            hits = [e for e in enum if str(e).strip().casefold() == needle]
            if len(hits) == 1:
                self.repairs.append(Repair("enum_normalize", path, f"{value!r} -> {hits[0]!r}"))
                return hits[0]
            # Separator-insensitive pass: "in progress" / "in-progress" -> "in_progress".
            loose = [e for e in enum if normalize_key(str(e)) == normalize_key(value)]
            if len(loose) == 1:
                self.repairs.append(Repair("enum_normalize", path, f"{value!r} -> {loose[0]!r}"))
                return loose[0]
        return value

    def _coerce(self, value: Any, types: list[str], path: str) -> Any:
        for json_type in types:
            converted, ok = self._convert(value, json_type)
            if ok:
                if json_type not in ("array", "object"):
                    kind = "type_coerce"
                elif json_type == "array" and converted == [value]:
                    kind = "array_wrap"
                else:
                    kind = "json_parse"
                self.repairs.append(
                    Repair(kind, path, f"{value!r} ({type(value).__name__}) -> {json_type}")
                )
                return converted
        return value

    @staticmethod
    def _convert(value: Any, json_type: str) -> tuple[Any, bool]:
        text = value.strip() if isinstance(value, str) else None
        if json_type == "integer":
            if text is not None and _INT_RE.match(text):
                return int(text), True
            if text is not None and _FLOAT_RE.match(text) and float(text).is_integer():
                return int(float(text)), True
            if isinstance(value, float) and value.is_integer():
                return int(value), True
        elif json_type == "number":
            if text is not None and _FLOAT_RE.match(text):
                number = float(text)
                if math.isfinite(number):
                    return (int(number) if _INT_RE.match(text) else number), True
        elif json_type == "boolean":
            if text is not None and text.lower() in _TRUE:
                return True, True
            if text is not None and text.lower() in _FALSE:
                return False, True
            if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
                return bool(value), True
        elif json_type == "string":
            if isinstance(value, int | float) and not isinstance(value, bool):
                return str(value), True
        elif json_type == "null":
            if text is not None and text.lower() in ("null", "none"):
                return None, True
        elif json_type in ("array", "object"):
            want: type = list if json_type == "array" else dict
            if text is not None and text[:1] in "[{":
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, want):
                    return parsed, True
            if json_type == "array" and value is not None and not isinstance(value, dict):
                return [value], True
        return value, False


def heal_arguments(
    arguments: dict[str, Any] | None, schema: Schema, cutoff: float = 0.75
) -> HealResult:
    """Repair `arguments` against `schema` (a tool `inputSchema`). Never raises on bad input."""
    healer = _Healer(schema, cutoff)
    args = dict(arguments or {})
    healed = healer.heal_object(args, healer.resolve(schema), "")
    return HealResult(arguments=healed, repairs=healer.repairs)
