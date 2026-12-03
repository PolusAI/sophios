"""0.2.0 `.wic` (`workflow:` / `tool:`) TypedDict surface AST, Stage-1 parser, and YAML 1.2 writer."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Literal, NotRequired, TypeAlias, TypedDict, cast
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from sophios.kernel import abt, types
from . import schema, syntax
from .elaborate import (
    check_yaml_literal,
    coerce_expr,
    elaborate_tool,
    elaborate_workflow,
    project_output_type,
    static_error_to_diagnostic,
)

__all__ = [
    "ChooseBranchDict",
    "ChooseDict",
    "MapDict",
    "MatchDict",
    "NeedsDict",
    "StageDict",
    "StepDict",
    "TolerateDict",
    "ToolDict",
    "ToolWicDoc",
    "WicDoc",
    "WorkflowDict",
    "WorkflowWicDoc",
    "check_yaml_literal",
    "coerce_expr",
    "elaborate_tool",
    "elaborate_workflow",
    "format_type",
    "from_wic",
    "parse_wic",
    "project_output_type",
    "static_error_to_diagnostic",
    "write_wic",
]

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
        "map": MapDict,
        "when": str,
        "match": MatchDict,
        "choose": ChooseDict,
        "on_failure": Literal["tolerate"] | TolerateDict,
        "after": list[str],
        "labels": list[str],
        "todo": str,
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
        "todo": NotRequired[str],
    },
)

WorkflowDict = TypedDict(
    "WorkflowDict",
    {
        "workflow": str,
        "inputs": NotRequired[dict[str, str]],
        "steps": NotRequired[dict[str, StepDict]],
        "outputs": NotRequired[dict[str, Any]],
        "todo": NotRequired[str],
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


WicDoc: TypeAlias = ToolWicDoc | WorkflowWicDoc


def _err(diags: list[diagnostics.Diagnostic], msg: str, fix: str, span: diagnostics.SourceSpan | None) -> None:
    diags.append(syntax.diag_err(diagnostics.Code.E102, msg, fix, span))


def _check_binder(val: Any, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]) -> None:
    if not (isinstance(val, TaggedScalar) and syntax.tag_of(val) == "!&"):
        _err(diags, "Binder must use `!& name`", "Prefix binder with `!&`.", span)
        return
    name = str(val.value)
    if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
        _err(diags, f"Invalid binder {name!r}", "Use a non-reserved identifier.", span)


def _check_substep(name: str, body: Any, path: str, diags: list[diagnostics.Diagnostic]) -> None:
    if not isinstance(body, dict) or not any(k in body for k in ("run", "match", "choose")):
        return
    schema.validate_doc("step", body, path, diags)
    _check_step(name, cast(StepDict, body), path, diags)


def _check_step(name: str, step: StepDict, path: str, diags: list[diagnostics.Diagnostic]) -> None:
    span = syntax.span_of(step, path)
    if "todo" in step:
        _err(diags, f"Unfinished `todo` in {name!r}", "Remove `todo:`.", syntax.span_of(step, path, "todo"))
    if sum(k in step for k in ("run", "match", "choose")) != 1:
        _err(diags, f"Step {name!r} needs exactly one of `run`, `match`, `choose`", "Pick one.", span)
    if (mp := step.get("map")) is not None and "as" in mp:
        _check_binder(mp["as"], syntax.span_of(mp, path, "as"), diags)
    if (outs := step.get("out")) is not None:
        for k, v in outs.items():
            _check_binder(v, syntax.span_of(outs, path, k), diags)
    if (mt := step.get("match")) is not None and isinstance(cases := mt.get("cases"), dict):
        for lbl, arm in cases.items():
            if not isinstance(arm, dict):
                continue
            if "as" in arm:
                _check_binder(arm["as"], syntax.span_of(arm, path, "as"), diags)
            _check_substep(f"{name}_{lbl}", {k: v for k, v in arm.items() if k != "as"}, path, diags)
    if (ch := step.get("choose")) is not None:
        for idx, br in enumerate(ch.get("branches", ())):
            if isinstance(br, dict):
                _check_substep(f"{name}_br{idx}", br.get("then"), path, diags)
        _check_substep(f"{name}_default", ch.get("default"), path, diags)


def parse_wic(
    text: str, path: str = "<string>"
) -> tuple[WicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse and Stage-1 validate a 0.2.0 `.wic` document (`tool:` or `workflow:`)."""
    root, ydiags = syntax.parse_yaml(text, path)
    if ydiags or root is None:
        return None, ydiags
    span = syntax.span_of(root, path)
    if not isinstance(root, dict):
        return None, (syntax.diag_err(diagnostics.Code.E102, "Root must be a YAML mapping", "Start with `workflow:` or `tool:`.", span),)
    if "tool" in root:
        kind: Literal["tool", "workflow"] = "tool"
    elif "workflow" in root:
        kind = "workflow"
    else:
        return None, (syntax.diag_err(diagnostics.Code.E102, "Missing `workflow:` or `tool:` root key", "Add `workflow:` or `tool:`.", span),)
    diags: list[diagnostics.Diagnostic] = []
    schema.validate_doc(kind, root, path, diags)
    if not isinstance(root[kind], str) or not syntax.IDENT_RE.match(root[kind]):
        _err(diags, f"Invalid {kind} name {root[kind]!r}", "Use a valid identifier.", span)
    if "todo" in root:
        _err(diags, f"Unfinished `todo`: {root['todo']}", "Remove `todo:`.", syntax.span_of(root, path, "todo"))
    if kind == "tool":
        if sum(k in root for k in ("command", "entrypoint", "script")) != 1:
            _err(diags, "Tool needs exactly one of `command`, `entrypoint`, or `script`", "Keep one body key.", span)
        return (ToolWicDoc(cast(ToolDict, root), path, span), ()) if not diags else (None, tuple(diags))
    if isinstance(steps := root.get("steps"), dict):
        for sname, sbody in steps.items():
            if isinstance(sname, str) and isinstance(sbody, dict):
                _check_step(sname, cast(StepDict, sbody), path, diags)
    return (WorkflowWicDoc(cast(WorkflowDict, root), path, span), ()) if not diags else (None, tuple(diags))


def format_type(typ: syntax.SurfaceType) -> str:
    """Format a Kernel or Surface type into canonical 0.2.0 `type_expr` syntax."""
    match typ:
        case syntax.UnionT(members):
            return " | ".join(format_type(m) for m in members)
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT():
            return syntax.union_label(typ)
        case types.AnyT():
            return "Any"
        case types.RecordT(()):
            return "Unit"
        case types.FileT(fmt, enc, comps):
            args = [*([] if fmt is None else [fmt]), *([] if enc is None else [f"enc={enc}"])]
            if comps:
                args.append("companions=[" + ", ".join(json.dumps(c) for c in sorted(comps)) + "]")
            return f"File({', '.join(args)})" if args else "File"
        case types.DirT(fmt, of):
            return f"Dir({fmt})" if fmt else (f"Dir(of={format_type(of)})" if of else "Dir")
        case types.ListT(elem):
            return f"List({format_type(elem)})"
        case types.MapT(val_t):
            return f"Map({format_type(val_t)})"
        case types.SumT() as opt if types.is_opt(opt):
            return f"Opt({format_type(opt.arms['Some'])})"
        case types.SumT() as et if types.is_enum(et):
            return f"Enum({', '.join(l for l, _ in et.items)})"
        case types.RecordT(items):
            return "Record(" + ", ".join(f"{k}: {format_type(v)}" for k, v in items) + ")"
        case types.SumT(items):
            return "Sum(" + ", ".join(f"{k}: {format_type(v)}" for k, v in items) + ")"
        case _:
            return str(typ)


def write_wic(doc: WicDoc | ToolDict | WorkflowDict) -> str:
    """Serialize a 0.2.0 WicDoc or TypedDict to canonical YAML 1.2 `.wic` text."""
    return syntax.dump_yaml(doc.data if isinstance(doc, (ToolWicDoc, WorkflowWicDoc)) else doc)


def from_wic(
    text: str, resolver: syntax.ToolResolver | None = None, path: str = "<string>"
) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse and elaborate a 0.2.0 `.wic` document into a verified Kernel Task or Workflow."""
    doc, pdiags = parse_wic(text, path)
    if pdiags or doc is None:
        return None, pdiags
    if isinstance(doc, ToolWicDoc):
        return elaborate_tool(doc)
    return elaborate_workflow(doc, resolver or syntax.DictResolver({}))
