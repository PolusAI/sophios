"""Single-source-of-truth 0.2.0 Draft-07 JSON Schema and span-aware Stage-1 validator."""
from dataclasses import dataclass
import functools
from typing import Any, Literal, NotRequired, TypedDict
import jsonschema
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from . import syntax

NeedsDict = TypedDict(
    "NeedsDict",
    {
        "cores": int,
        "memory": str,
        "disk": str,
        "gpus": int,
        "time": str,
        "network": bool,
        "env": dict[str, str],
    },
    total=False,
)

StageDict = TypedDict(
    "StageDict",
    {"input": str, "as": str, "writable": bool, "name": str, "text": str},
    total=False,
)

TolerateDict = TypedDict("TolerateDict", {"tolerate": list[int]})

MapDict = TypedDict("MapDict", {"over": Any, "as": Any, "drop_nulls": NotRequired[bool]})

MatchDict = TypedDict("MatchDict", {"on": Any, "cases": dict[Any, Any]})

ChooseBranchDict = TypedDict("ChooseBranchDict", {"when": str, "then": Any})

ChooseDict = TypedDict("ChooseDict", {"branches": list[ChooseBranchDict], "default": Any})

StepDict = TypedDict(
    "StepDict",
    {
        "run": str,
        "in": dict[str, Any],
        "out": dict[str, Any],
        "map": MapDict | list[MapDict],
        "when": str,
        "match": MatchDict,
        "choose": ChooseDict,
        "on_failure": Literal["tolerate"] | TolerateDict,
        "after": list[str],
        "labels": list[str],
    },
    total=False,
)

ToolDict = TypedDict(
    "ToolDict",
    {
        "tool": str,
        "container": NotRequired[str],
        "needs": NotRequired[NeedsDict],
        "labels": NotRequired[list[str]],
        "inputs": NotRequired[dict[str, str]],
        "outputs": NotRequired[dict[str, str]],
        "command": NotRequired[str],
        "entrypoint": NotRequired[str],
        "script": NotRequired[str],
        "interp": NotRequired[list[str]],
        "stdin": NotRequired[str],
        "stdout": NotRequired[str],
        "stderr": NotRequired[str],
        "stage": NotRequired[list[StageDict]],
    },
)

WorkflowDict = TypedDict(
    "WorkflowDict",
    {
        "workflow": str,
        "inputs": NotRequired[dict[str, str]],
        "steps": NotRequired[dict[str, StepDict]],
        "outputs": NotRequired[dict[str, Any]],
    },
)


@dataclass(frozen=True, slots=True)
class ToolWicDoc:
    """Stage-1 validated 0.2.0 `tool:` document with source metadata."""

    data: ToolDict
    path: str = "<string>"
    span: diagnostics.SourceSpan | None = None


@dataclass(frozen=True, slots=True)
class WorkflowWicDoc:
    """Stage-1 validated 0.2.0 `workflow:` document with source metadata."""

    data: WorkflowDict
    path: str = "<string>"
    span: diagnostics.SourceSpan | None = None


type WicDoc = ToolWicDoc | WorkflowWicDoc


@functools.cache
def _schemas() -> tuple[dict[str, Any], dict[str, jsonschema.Draft7Validator]]:
    str_s: dict[str, Any] = {"type": "string"}
    ident_str: dict[str, Any] = {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"}
    str_map: dict[str, Any] = {"type": "object", "additionalProperties": str_s}
    str_list: dict[str, Any] = {"type": "array", "items": str_s}

    needs_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "cores": {"type": "integer", "minimum": 1},
            "memory": str_s,
            "disk": str_s,
            "gpus": {"type": "integer", "minimum": 0},
            "time": str_s,
            "network": {"type": "boolean"},
            "env": str_map,
        },
        "additionalProperties": False,
    }

    stage_s: dict[str, Any] = {
        "type": "object",
        "properties": {"input": str_s, "as": str_s, "writable": {"type": "boolean"}, "name": str_s, "text": str_s},
        "additionalProperties": False,
    }

    on_failure_s: dict[str, Any] = {
        "anyOf": [
            {"const": "tolerate"},
            {
                "type": "object",
                "properties": {"tolerate": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1}},
                "required": ["tolerate"],
                "additionalProperties": False,
            },
        ]
    }

    map_clause_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "over": {},
            "as": {"anyOf": [str_s, {"type": "array", "items": str_s, "minItems": 1}]},
            "drop_nulls": {"type": "boolean"},
        },
        "required": ["over", "as"],
        "additionalProperties": False,
    }

    step_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run": str_s,
            "in": {"type": "object"},
            "out": str_map,
            "when": str_s,
            "map": {"anyOf": [map_clause_s, {"type": "array", "items": map_clause_s, "minItems": 1}]},
            "match": {
                "type": "object",
                "properties": {"on": {}, "cases": {"type": "object", "minProperties": 1}},
                "required": ["on", "cases"],
                "additionalProperties": False,
            },
            "choose": {
                "type": "object",
                "properties": {
                    "branches": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"when": str_s, "then": {}},
                            "required": ["when", "then"],
                            "additionalProperties": False,
                        },
                    },
                    "default": {},
                },
                "required": ["branches", "default"],
                "additionalProperties": False,
            },
            "on_failure": on_failure_s,
            "after": str_list,
            "labels": str_list,
        },
        "oneOf": [{"required": ["run"]}, {"required": ["match"]}, {"required": ["choose"]}],
        "additionalProperties": False,
    }

    tool_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "tool": ident_str,
            "container": str_s,
            "needs": needs_s,
            "labels": str_list,
            "inputs": str_map,
            "outputs": str_map,
            "command": str_s,
            "entrypoint": str_s,
            "script": str_s,
            "interp": str_list,
            "stdin": str_s,
            "stdout": str_s,
            "stderr": str_s,
            "stage": {"type": "array", "items": stage_s},
        },
        "required": ["tool"],
        "oneOf": [{"required": ["command"]}, {"required": ["entrypoint"]}, {"required": ["script"]}],
        "additionalProperties": False,
    }

    workflow_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "workflow": ident_str,
            "inputs": str_map,
            "steps": {"type": "object", "additionalProperties": step_s},
            "outputs": {"type": "object"},
        },
        "required": ["workflow"],
        "additionalProperties": False,
    }

    root_s: dict[str, Any] = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "Sophios 0.2.0 Workflow / Tool (.wic)",
        "anyOf": [tool_s, workflow_s],
    }

    validators = {
        "tool": jsonschema.Draft7Validator(tool_s),
        "workflow": jsonschema.Draft7Validator(workflow_s),
        "step": jsonschema.Draft7Validator(step_s),
    }
    return root_s, validators


def generate_schema_0_2_0() -> dict[str, Any]:
    """Return the single-source Draft-07 JSON Schema for 0.2.0 `.wic` documents."""
    return _schemas()[0]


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
    for err in _schemas()[1][kind].iter_errors(_strip_tags(data)):
        span = _span_at(data, tuple(err.absolute_path), path)
        diags.append(syntax.diag_err(diagnostics.Code.E102, err.message, "Match the 0.2.0 `.wic` schema.", span))
