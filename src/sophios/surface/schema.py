"""Single-source-of-truth 0.2.0 Draft-07 JSON Schema and span-aware Stage-1 validator."""
from __future__ import annotations

from typing import Any
import jsonschema
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from . import syntax

_STR: dict[str, Any] = {"type": "string"}
_STR_MAP: dict[str, Any] = {"type": "object", "additionalProperties": _STR}
_STR_LIST: dict[str, Any] = {"type": "array", "items": _STR}

_NEEDS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cores": {"type": "integer", "minimum": 1}, "memory": _STR, "disk": _STR,
        "gpus": {"type": "integer", "minimum": 0}, "time": _STR, "network": {"type": "boolean"}, "env": _STR_MAP,
    },
    "additionalProperties": False,
}

_STAGE: dict[str, Any] = {
    "type": "object",
    "properties": {"input": _STR, "as": _STR, "writable": {"type": "boolean"}, "name": _STR, "text": _STR},
    "additionalProperties": False,
}

_ON_FAILURE: dict[str, Any] = {
    "anyOf": [
        {"const": "tolerate"},
        {
            "type": "object",
            "properties": {"tolerate": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1}},
            "required": ["tolerate"], "additionalProperties": False,
        },
    ]
}

STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run": _STR, "in": {"type": "object"}, "out": _STR_MAP, "when": _STR,
        "map": {
            "type": "object",
            "properties": {"over": {}, "as": _STR, "drop_nulls": {"type": "boolean"}},
            "required": ["over", "as"], "additionalProperties": False,
        },
        "match": {
            "type": "object",
            "properties": {"on": {}, "cases": {"type": "object", "minProperties": 1}},
            "required": ["on", "cases"], "additionalProperties": False,
        },
        "choose": {
            "type": "object",
            "properties": {
                "branches": {
                    "type": "array",
                    "items": {
                        "type": "object", "properties": {"when": _STR, "then": {}},
                        "required": ["when", "then"], "additionalProperties": False,
                    },
                },
                "default": {},
            },
            "required": ["branches", "default"], "additionalProperties": False,
        },
        "on_failure": _ON_FAILURE, "after": _STR_LIST, "labels": _STR_LIST, "todo": _STR,
    },
    "additionalProperties": False,
}

TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool": _STR, "container": _STR, "needs": _NEEDS, "labels": _STR_LIST,
        "inputs": _STR_MAP, "outputs": _STR_MAP, "command": _STR, "entrypoint": _STR,
        "script": _STR, "interp": _STR_LIST, "stdin": _STR, "stdout": _STR, "stderr": _STR,
        "stage": {"type": "array", "items": _STAGE}, "todo": _STR,
    },
    "required": ["tool"], "additionalProperties": False,
}

WORKFLOW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "workflow": _STR, "inputs": _STR_MAP,
        "steps": {"type": "object", "additionalProperties": STEP_SCHEMA},
        "outputs": {"type": "object"}, "todo": _STR,
    },
    "required": ["workflow"], "additionalProperties": False,
}

_VALIDATORS: dict[str, jsonschema.Draft7Validator] = {
    "tool": jsonschema.Draft7Validator(TOOL_SCHEMA),
    "workflow": jsonschema.Draft7Validator(WORKFLOW_SCHEMA),
    "step": jsonschema.Draft7Validator(STEP_SCHEMA),
}


def generate_schema_0_2_0() -> dict[str, Any]:
    """Return the single-source Draft-07 JSON Schema for 0.2.0 `.wic` documents."""
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "Sophios 0.2.0 Workflow / Tool (.wic)",
        "anyOf": [TOOL_SCHEMA, WORKFLOW_SCHEMA],
    }


def _strip_tags(obj: Any) -> Any:
    if isinstance(obj, TaggedScalar):
        return str(obj.value)
    if isinstance(obj, dict):
        return {("Null" if k is None else k): _strip_tags(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_tags(x) for x in obj]
    return obj


def _span_at(root: Any, err_path: tuple[Any, ...], path: str) -> diagnostics.SourceSpan:
    cur = root
    for seg in err_path[:-1]:
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and isinstance(seg, int) and seg < len(cur):
            cur = cur[seg]
        else:
            break
    last = err_path[-1] if err_path else None
    return syntax.span_of(cur, path, last if isinstance(cur, dict) and last in cur else None)


def validate_doc(
    kind: str, data: Any, path: str, diags: list[diagnostics.Diagnostic]
) -> None:
    """Validate a ruamel.yaml mapping against Draft-07 schema with exact SourceSpans."""
    for err in _VALIDATORS[kind].iter_errors(_strip_tags(data)):
        span = _span_at(data, tuple(err.absolute_path), path)
        diags.append(syntax.diag_err(diagnostics.Code.E102, err.message, "Match the 0.2.0 `.wic` schema.", span))
