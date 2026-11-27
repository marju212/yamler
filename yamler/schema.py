"""Offline validation against the bundled GitLab editor schema.

Implements the draft-07 assertion keywords present in this exact schema.
Formats are annotations (draft-07 section 7.2). Only local references exist.
Paths contain mapping keys and zero-based sequence indexes.
"""
import json
import re
from functools import lru_cache
from pathlib import Path

from .parser import Reference


SCHEMA = Path(__file__).with_name("schemas") / "gitlab-ci-v19.5.1-ee.json"


def _type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        if isinstance(value, int) or value.is_integer():
            return "integer"
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _identity(value):
    """Hash JSON values with draft-07 equality (true differs from 1)."""
    if isinstance(value, dict):
        return "object", frozenset((k, _identity(v)) for k, v in value.items())
    if isinstance(value, list):
        return "array", tuple(_identity(item) for item in value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "number", value
    return _type(value), value


def _unresolved(value):
    if isinstance(value, dict):
        return any(_unresolved(child) for child in value.values())
    if isinstance(value, list):
        return any(_unresolved(child) for child in value)
    return isinstance(value, Reference)


class _Validator:
    def __init__(self, schema):
        self.root = schema

    def resolve(self, ref):
        # Pointers in the bundled schema refer directly to definitions.
        prefix, name = ref.rsplit("/", 1)
        if prefix != "#/definitions":
            raise ValueError("Unsupported schema reference: " + ref)
        return self.root["definitions"][name]

    def check(self, schema, value, path):
        if isinstance(value, Reference):
            return  # An external include owns this value.
        if "$ref" in schema:
            yield from self.check(self.resolve(schema["$ref"]), value, path)
            return

        actual = _type(value)
        expected = schema.get("type")
        if isinstance(expected, str):
            expected = [expected]
        if expected and actual not in expected and not (actual == "integer" and "number" in expected):
            yield path, f"Expected {' or '.join(expected)}, got {actual}."
            return

        if "enum" in schema or "const" in schema:
            options = schema["enum"] if "enum" in schema else [schema["const"]]
            if all(_identity(value) != _identity(option) for option in options):
                names = ", ".join(json.dumps(option, ensure_ascii=False) for option in options)
                yield path, f"Allowed values are {names}."
        if actual == "object":
            yield from self.object_errors(schema, value, path)
        elif actual == "array":
            yield from self.array_errors(schema, value, path)
        elif actual == "string":
            yield from self.bounds(schema, len(value), path, "minLength", "maxLength", "The text length")
            if "pattern" in schema and not re.search(schema["pattern"], value, flags=re.ASCII):
                yield path, f"The text must match {schema['pattern']!r}."
        elif actual in ("number", "integer"):
            yield from self.bounds(schema, value, path, "minimum", "maximum", "The number")

        for branch in schema.get("allOf", ()):
            yield from self.check(branch, value, path)
        for keyword in ("anyOf", "oneOf"):
            if keyword in schema:
                yield from self.alternatives(keyword, schema[keyword], value, path)
        if "if" in schema:
            condition = schema["if"]
            unknown = isinstance(value, dict) and any(
                isinstance(value.get(key), Reference) for key in condition.get("properties", {})
            )
            if not unknown and next(self.check(condition, value, path), None) is None:
                yield from self.check(schema.get("then", {}), value, path)
        if "not" in schema and next(self.check(schema["not"], value, path), None) is None:
            forbidden = schema["not"]
            if "required" in forbidden:
                key = forbidden["required"][0]
                yield path + (key,), f"Key {key!r} is not allowed in this configuration."
            else:
                yield path, "The value is not allowed in this configuration."

    @staticmethod
    def bounds(schema, value, path, low, high, label):
        if low in schema and value < schema[low]:
            yield path, f"{label} must be at least {schema[low]}."
        if high in schema and value > schema[high]:
            yield path, f"{label} must be at most {schema[high]}."

    def object_errors(self, schema, value, path):
        yield from self.bounds(schema, len(value), path, "minProperties", "maxProperties", "The number of keys")
        for key in schema.get("required", ()):
            if key not in value:
                yield path, f"Required key {key!r} is missing."
        for key, dependencies in schema.get("dependencies", {}).items():
            if key in value:
                for dependency in dependencies:
                    if dependency not in value:
                        yield path + (key,), f"Key {key!r} requires {dependency!r}."

        explicit = schema.get("properties", {})
        patterns = schema.get("patternProperties", {})
        for key, child in value.items():
            child_path = path + (key,)
            if not isinstance(key, str):
                yield child_path, "The key must be a string."
                continue
            matches = [rule for pat, rule in patterns.items() if re.search(pat, key, re.ASCII)]
            if key in explicit:
                matches.append(explicit[key])
            if not matches:
                extra = schema.get("additionalProperties", True)
                if extra is False:
                    yield child_path, f"Unknown key {key!r}."
                elif isinstance(extra, dict):
                    matches.append(extra)
            for rule in matches:
                yield from self.check(rule, child, child_path)

    def array_errors(self, schema, value, path):
        yield from self.bounds(schema, len(value), path, "minItems", "maxItems", "The number of items")
        seen = set()
        for index, child in enumerate(value):
            if schema.get("uniqueItems"):
                token = _identity(child)
                if token in seen:
                    yield path + (index,), "List items must be unique."
                seen.add(token)
            if "items" in schema:
                yield from self.check(schema["items"], child, path + (index,))

    def alternatives(self, keyword, choices, value, path):
        branches = []
        matches = 0
        for choice in choices:
            errors = list(self.check(choice, value, path))
            if not errors:
                if keyword == "anyOf":
                    return
                matches += 1
            else:
                branches.append(errors)
        if matches == 1:
            return
        if matches > 1:
            if _unresolved(value):
                return
            yield path, "The configuration matches several mutually exclusive alternatives."
            return

        # Select diagnostics from the branch that describes the supplied keys
        # (e.g. a project include missing file), keeping their original paths.
        ranked = []
        types = []
        for branch, errors in zip(choices, branches):
            if "$ref" in branch:
                branch = self.resolve(branch["$ref"])
            actual = _type(value)
            expected = branch.get("type")
            allowed = [expected] if isinstance(expected, str) else expected or []
            types.extend(allowed)
            compatible = not allowed or actual in allowed or (actual == "integer" and "number" in allowed)
            shared = branch.get("properties", {}).keys() & value.keys() if isinstance(value, dict) else set()
            discriminators = sum(
                "enum" in branch["properties"][key] and value[key] in branch["properties"][key]["enum"]
                for key in shared
            )
            depth = max(len(p) for p, _ in errors)
            ranked.append(((compatible, len(shared), discriminators, depth, -len(errors)), errors))

        score = max(rank for rank, _ in ranked)
        candidates = [errors for rank, errors in ranked if rank == score]
        if all("const" in branch for branch in choices):
            values = ", ".join(str(branch["const"]) for branch in choices)
            yield path, f"Allowed values are {values}."
        elif not score[0] and types:
            yield path, f"Expected {' or '.join(dict.fromkeys(types))}, got {_type(value)}."
        elif all(errors == candidates[0] for errors in candidates):
            yield from candidates[0]
        else:
            yield path, "The value matches none of the schema's allowed alternatives."


@lru_cache(maxsize=1)
def _bundled_validator():
    with SCHEMA.open(encoding="utf-8") as stream:
        return _Validator(json.load(stream))


def validate(data):
    """Yield unique (path, message) errors for a pipeline or partial root."""
    validator = _bundled_validator()
    errors = validator.check(validator.root, data, ())
    yield from dict.fromkeys(errors)
