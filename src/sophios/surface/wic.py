"""0.2.0 `.wic` (`workflow:` / `tool:`) TypedDict surface AST, Stage-1 parser, and YAML 1.2 writer."""
from typing import Any, Literal, cast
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
from .lift import to_wic_doc, val_to_yaml
from .schema import (
    ChooseArmDict,
    ChooseElseDict,
    ChooseWhenDict,
    GroupByDict,
    JoinDict,
    MapDict,
    MatchDict,
    NeedsDict,
    ScriptDict,
    StageDict,
    StageInputDict,
    StageTextDict,
    StepDict,
    TolerateDict,
    ToolDict,
    ToolWicDoc,
    UnboxDict,
    WicDoc,
    WorkflowDict,
    WorkflowWicDoc,
)

__all__ = [
    "ChooseArmDict",
    "ChooseElseDict",
    "ChooseWhenDict",
    "GroupByDict",
    "JoinDict",
    "MapDict",
    "MatchDict",
    "NeedsDict",
    "ScriptDict",
    "StageDict",
    "StageInputDict",
    "StageTextDict",
    "StepDict",
    "TolerateDict",
    "ToolDict",
    "ToolWicDoc",
    "UnboxDict",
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
    "to_wic_doc",
    "val_to_yaml",
    "write_wic",
]

_STEP_BODY_KEYS: tuple[str, ...] = (
    "run", "match", "choose", "flatten", "zip", "product", "group_by", "join", "box", "unbox",
)
# What `StepMeta` holds: only a step of the workflow has one, so an arm cannot carry these.
_STEP_ONLY_KEYS: tuple[str, ...] = ("title", "labels")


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
    if not isinstance(body, dict) or not any(k in body for k in _STEP_BODY_KEYS):
        return
    for key in _STEP_ONLY_KEYS:
        if key in body:
            _err(
                diags,
                f"`{key}:` belongs to a step; an arm of `match` or `choose` cannot carry it",
                f"Move `{key}:` to the step that holds the arm.",
                syntax.span_of(body, path, key),
            )
    schema.validate_doc("step", body, path, diags)
    _check_step(name, cast(StepDict, body), path, diags)


def _check_doc(root: Any, path: str, diags: list[diagnostics.Diagnostic]) -> Literal["tool", "workflow"] | None:
    """Stage-1 validate one `tool:` or `workflow:` mapping and every document written in a step's `run:`."""
    span = syntax.span_of(root, path)
    if not isinstance(root, dict):
        _err(diags, "Root must be a YAML mapping", "Start with `workflow:` or `tool:`.", span)
        return None
    if "tool" in root:
        schema.validate_doc("tool", root, path, diags)
        return "tool"
    if "workflow" not in root:
        _err(diags, "Missing `workflow:` or `tool:` root key", "Add `workflow:` or `tool:`.", span)
        return None
    schema.validate_doc("workflow", root, path, diags)
    if isinstance(steps := root.get("steps"), dict):
        for sname, sbody in steps.items():
            if isinstance(sname, str) and isinstance(sbody, dict):
                _check_step(sname, cast(StepDict, sbody), path, diags)
    return "workflow"


def _check_step(name: str, step: StepDict, path: str, diags: list[diagnostics.Diagnostic]) -> None:
    if isinstance(inline := step.get("run"), dict):
        _check_doc(inline, path, diags)
    if (mp := step.get("map")) is not None:
        for clause in (mp if isinstance(mp, list) else [mp]):
            if not isinstance(clause, dict) or "as" not in clause:
                continue
            raw_as = clause["as"]
            raw_over = clause.get("over")
            cspan = syntax.span_of(clause, path)
            if isinstance(raw_as, list):
                for idx, item in enumerate(raw_as):
                    _check_binder(item, syntax.span_of(raw_as, path, idx), diags)
                if not isinstance(raw_over, list) or len(raw_over) != len(raw_as):
                    _err(diags, "Lockstep map requires `over` and `as` lists of equal length",
                         "Match `over` and `as` list lengths.", cspan)
                if clause.get("drop_nulls") and len(raw_as) > 1:
                    _err(diags, "`drop_nulls` is only supported on single-list `map`",
                         "Filter nulls before lockstep mapping.", cspan)
            else:
                _check_binder(raw_as, syntax.span_of(clause, path, "as"), diags)
                if isinstance(raw_over, list):
                    _err(diags, "Lockstep map requires `as` list matching `over`",
                         "Provide a list of `!&` binders in `as`.", cspan)
    outs = step.get("out")
    if isinstance(outs, dict):
        for k, v in outs.items():
            _check_binder(v, syntax.span_of(outs, path, k), diags)
    elif outs is not None:
        _check_binder(outs, syntax.span_of(step, path, "out"), diags)
    if isinstance(mt := step.get("match"), dict) and isinstance(cases := mt.get("cases"), dict):
        for lbl, arm in cases.items():
            if not isinstance(arm, dict):
                continue
            if "as" in arm:
                _check_binder(arm["as"], syntax.span_of(arm, path, "as"), diags)
            _check_substep(f"{name}_{lbl}", {k: v for k, v in arm.items() if k != "as"}, path, diags)
    if isinstance(ch := step.get("choose"), list):
        if not ch or not isinstance(ch[-1], dict) or "else" not in ch[-1]:
            _err(
                diags,
                "`choose` must end with an `{ else: ... }` arm",
                "Add final `{ else: ... }` arm.",
                syntax.span_of(step, path, "choose"),
            )
        for idx, arm in enumerate(ch):
            if not isinstance(arm, dict):
                continue
            if "else" in arm:
                if idx != len(ch) - 1:
                    _err(
                        diags,
                        "`else` must be the final arm of `choose`",
                        "Move `else` to the end.",
                        syntax.span_of(ch, path, idx),
                    )
                _check_substep(f"{name}_else", arm["else"], path, diags)
            elif "when" in arm:
                rest = {k: v for k, v in arm.items() if k != "when"}
                body = rest["then"] if set(rest) == {"then"} else rest
                _check_substep(f"{name}_br{idx}", body, path, diags)


def parse_wic(
    text: str, path: str = "<string>"
) -> tuple[WicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse and Stage-1 validate a 0.2.0 `.wic` document (`tool:` or `workflow:`)."""
    root, ydiags = syntax.parse_yaml(text, path)
    if ydiags:
        return None, ydiags
    span = syntax.span_of(root, path)
    diags: list[diagnostics.Diagnostic] = []
    kind = _check_doc(root, path, diags)
    if diags or kind is None:
        return None, tuple(diags)
    if kind == "tool":
        return ToolWicDoc(cast(ToolDict, root), path, span), ()
    return WorkflowWicDoc(cast(WorkflowDict, root), path, span), ()


def format_type(typ: types.Type) -> str:
    """Format a Kernel type into canonical 0.2.0 `type_expr` syntax."""
    match typ:
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT():
            return syntax.union_label(typ)
        case types.AnyT():
            return "Any"
        case types.RecordT(()):
            return "Unit"
        case types.FileT(fmt, enc, comps):
            args: list[str] = []
            if fmt is not None:
                args.append(fmt)
            if enc is not None:
                args.append(f"enc={enc}")
            if comps:
                quoted = ", ".join(syntax.format_quoted(c) for c in sorted(comps))
                args.append(f"companions=[{quoted}]")
            return f"File({', '.join(args)})" if args else "File"
        case types.DirT(fmt, of):
            if fmt:
                return f"Dir({fmt})"
            if of:
                return f"Dir(of={format_type(of)})"
            return "Dir"
        case types.ListT(elem):
            return f"List({format_type(elem)})"
        case types.MapT(val_t):
            return f"Map({format_type(val_t)})"
        case types.SumT() as opt if types.is_opt(opt):
            return f"Opt({format_type(opt.arms['Some'])})"
        case types.SumT() as et if types.is_enum(et):
            return f"Enum({', '.join(l for l, _ in et.items)})"
        case types.SumT() as ut if syntax.is_union_sum(ut):
            return " | ".join(format_type(v) for _, v in ut.items)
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
