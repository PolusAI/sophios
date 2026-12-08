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
        "gpu_runtime": str,
        "gpu_capability": str,
    },
    total=False,
)

StageInputDict = TypedDict(
    "StageInputDict",
    {"input": str, "as": str, "writable": NotRequired[bool]},
)

StageTextDict = TypedDict("StageTextDict", {"text": str, "as": str})

type StageDict = StageInputDict | StageTextDict

ScriptDict = TypedDict("ScriptDict", {"interp": str | list[str], "body": str})

TolerateDict = TypedDict("TolerateDict", {"tolerate": list[int]})

MapDict = TypedDict("MapDict", {"over": Any, "as": Any, "drop_nulls": NotRequired[bool]})

MatchDict = TypedDict("MatchDict", {"on": Any, "cases": dict[Any, Any]})

GroupByDict = TypedDict("GroupByDict", {"over": Any, "key": str})

JoinDict = TypedDict("JoinDict", {"left": Any, "right": Any, "on": str | list[str]})

UnboxDict = TypedDict("UnboxDict", {"value": Any, "as": str})

ChooseElseDict = TypedDict("ChooseElseDict", {"else": Any})

ChooseWhenDict = TypedDict(
    "ChooseWhenDict",
    {
        "when": str,
        "then": NotRequired[Any],
        "title": NotRequired[str],
        "run": NotRequired["str | ToolDict | WorkflowDict"],
        "in": NotRequired[dict[str, Any]],
        "out": NotRequired[Any],
        "map": NotRequired[MapDict | list[MapDict]],
        "match": NotRequired[MatchDict],
        "choose": NotRequired[list[Any]],
        "flatten": NotRequired[Any],
        "zip": NotRequired[list[Any]],
        "product": NotRequired[list[Any]],
        "group_by": NotRequired[GroupByDict],
        "join": NotRequired[JoinDict],
        "box": NotRequired[Any],
        "unbox": NotRequired[UnboxDict],
        "on_failure": NotRequired[Literal["tolerate"] | TolerateDict],
        "after": NotRequired[list[str]],
        "labels": NotRequired[list[str]],
    },
)

type ChooseArmDict = ChooseWhenDict | ChooseElseDict

StepDict = TypedDict(
    "StepDict",
    {
        "title": str,
        "run": "str | ToolDict | WorkflowDict",
        "in": dict[str, Any],
        "out": Any,
        "map": MapDict | list[MapDict],
        "when": str,
        "match": MatchDict,
        "choose": list[ChooseArmDict],
        "flatten": Any,
        "zip": list[Any],
        "product": list[Any],
        "group_by": GroupByDict,
        "join": JoinDict,
        "box": Any,
        "unbox": UnboxDict,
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
        "env": NotRequired[dict[str, str]],
        "labels": NotRequired[list[str]],
        "inputs": NotRequired[dict[str, str]],
        "outputs": NotRequired[dict[str, str]],
        "command": NotRequired[str],
        "entrypoint": NotRequired[str],
        "script": NotRequired[str | ScriptDict],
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
        "title": NotRequired[str],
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

    non_empty_str: dict[str, Any] = {"type": "string", "minLength": 1}

    needs_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "cores": {"type": "integer", "minimum": 1},
            "memory": str_s,
            "disk": str_s,
            "gpus": {"type": "integer", "minimum": 0},
            "time": str_s,
            "network": {"type": "boolean"},
            "gpu_runtime": non_empty_str,
            "gpu_capability": non_empty_str,
        },
        "additionalProperties": False,
    }

    stage_s: dict[str, Any] = {
        "oneOf": [
            {
                "type": "object",
                "properties": {"input": str_s, "as": str_s, "writable": {"type": "boolean"}},
                "required": ["input", "as"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {"text": str_s, "as": str_s},
                "required": ["text", "as"],
                "additionalProperties": False,
            },
        ]
    }

    script_s: dict[str, Any] = {
        "anyOf": [
            str_s,
            {
                "type": "object",
                "properties": {
                    "interp": {
                        "anyOf": [
                            non_empty_str,
                            {"type": "array", "items": non_empty_str, "minItems": 1},
                        ]
                    },
                    "body": str_s,
                },
                "required": ["interp", "body"],
                "additionalProperties": False,
            },
        ]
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

    map_s: dict[str, Any] = {"anyOf": [map_clause_s, {"type": "array", "items": map_clause_s, "minItems": 1}]}

    match_s: dict[str, Any] = {
        "type": "object",
        "properties": {"on": {}, "cases": {"type": "object", "minProperties": 1}},
        "required": ["on", "cases"],
        "additionalProperties": False,
    }

    out_s: dict[str, Any] = {"anyOf": [str_s, str_map]}

    group_by_s: dict[str, Any] = {
        "type": "object",
        "properties": {"over": {}, "key": ident_str},
        "required": ["over", "key"],
        "additionalProperties": False,
    }

    join_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "left": {},
            "right": {},
            "on": {
                "anyOf": [
                    ident_str,
                    {"type": "array", "items": ident_str, "minItems": 2, "maxItems": 2},
                ]
            },
        },
        "required": ["left", "right", "on"],
        "additionalProperties": False,
    }

    unbox_s: dict[str, Any] = {
        "type": "object",
        "properties": {"value": {}, "as": non_empty_str},
        "required": ["value", "as"],
        "additionalProperties": False,
    }

    # A step's target is named, or written in place as a whole document; `parse_wic` validates an inline one.
    run_s: dict[str, Any] = {
        "oneOf": [
            str_s,
            {"type": "object", "required": ["tool"]},
            {"type": "object", "required": ["workflow"]},
        ]
    }

    step_kinds: list[dict[str, Any]] = [
        {"required": [k]}
        for k in ("run", "match", "choose", "flatten", "zip", "product", "group_by", "join", "box", "unbox")
    ]

    choose_val_arm_s: dict[str, Any] = {
        "type": "object",
        "properties": {"when": str_s, "then": {}},
        "required": ["when", "then"],
        "additionalProperties": False,
    }

    choose_step_arm_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "when": str_s,
            "title": str_s,
            "run": run_s,
            "in": {"type": "object"},
            "out": out_s,
            "map": map_s,
            "match": match_s,
            "choose": {"type": "array", "minItems": 1},
            "flatten": {},
            "zip": {"type": "array", "minItems": 1},
            "product": {"type": "array", "minItems": 1},
            "group_by": group_by_s,
            "join": join_s,
            "box": {},
            "unbox": unbox_s,
            "on_failure": on_failure_s,
            "after": str_list,
            "labels": str_list,
        },
        "required": ["when"],
        "oneOf": step_kinds,
        "additionalProperties": False,
    }

    choose_else_s: dict[str, Any] = {
        "type": "object",
        "properties": {"else": {}},
        "required": ["else"],
        "additionalProperties": False,
    }

    choose_s: dict[str, Any] = {
        "type": "array",
        "minItems": 1,
        "items": {"oneOf": [choose_step_arm_s, choose_val_arm_s, choose_else_s]},
    }

    step_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "title": str_s,
            "run": run_s,
            "in": {"type": "object"},
            "out": out_s,
            "when": str_s,
            "map": map_s,
            "match": match_s,
            "choose": choose_s,
            "flatten": {},
            "zip": {"type": "array", "minItems": 1},
            "product": {"type": "array", "minItems": 1},
            "group_by": group_by_s,
            "join": join_s,
            "box": {},
            "unbox": unbox_s,
            "on_failure": on_failure_s,
            "after": str_list,
            "labels": str_list,
        },
        "oneOf": step_kinds,
        "additionalProperties": False,
    }

    tool_s: dict[str, Any] = {
        "type": "object",
        "properties": {
            "tool": ident_str,
            "container": str_s,
            "needs": needs_s,
            "env": str_map,
            "labels": str_list,
            "inputs": str_map,
            "outputs": str_map,
            "command": str_s,
            "entrypoint": str_s,
            "script": script_s,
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
            "title": str_s,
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
