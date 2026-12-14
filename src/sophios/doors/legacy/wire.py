"""Legacy 0.0.1 composition, anchor linking, override application, and Kernel Workflow elaboration."""
from collections import Counter
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass, field, replace
import json
import math
from pathlib import Path
import re
from typing import Any, Protocol

from sophios import diagnostics
from sophios.doors.protocols import sanitize_ident
from sophios.kernel.step_outputs import bind_step_outputs
from sophios.kernel import abt, statics, types

from .infer import (
    ConverterSpec,
    GraphEdge,
    InferencePolicy,
    LegacyGraph,
    PortMeta,
    StepNode,
    infer_graph,
)
from .parse import (
    AnchorRef,
    InlineLiteral,
    InputRef,
    LegacyDoc,
    LegacyStep,
    LegacyStepOverride,
    LegacyValue,
    StepPortRef,
    diag_err,
    parse_legacy_wic,
)

__all__ = [
    "LegacyBuildResult",
    "LegacyResolver",
    "OverrideLayer",
    "ResolvedTarget",
    "build_legacy_workflow",
    "kernel_port_metas",
    "load_legacy_wic",
]

type OverrideLayer = tuple[LegacyStepOverride, ...]


@dataclass(frozen=True, slots=True)
class _StepSite:
    """Authored step name and source span carried on `StepMeta.origin`."""

    authored_name: str
    index: int
    inferred_ports: frozenset[str] = frozenset()
    synthesized: bool = False
    span: diagnostics.SourceSpan | None = None


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    """Target resolved by `LegacyResolver` for one 0.0.1 step or converter."""

    name: str
    ref: str
    kernel: abt.Task | abt.Workflow
    child_graph: LegacyGraph | None = None
    exported_anchors: Mapping[str, str] = field(default_factory=dict)
    needed_anchors: Mapping[str, str] = field(default_factory=dict)
    in_formats: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    out_formats: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    input_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    is_v02: bool = False
    title: str | None = None


@dataclass(frozen=True, slots=True)
class LegacyBuildResult:
    """Result of compiling a 0.0.1 document into a Kernel `Workflow` plus legacy graph metadata."""

    workflow: abt.Workflow | None
    graph: LegacyGraph | None
    diagnostics: tuple[diagnostics.Diagnostic, ...]
    exported_anchors: Mapping[str, str]
    needed_anchors: Mapping[str, str]
    input_aliases: Mapping[str, tuple[str, ...]]
    title: str | None = None


class LegacyResolver(Protocol):
    """Cross-dialect resolver interface consumed by `doors/legacy/wire.py`."""

    def resolve_legacy_target(
        self,
        ref: str,
        span: diagnostics.SourceSpan,
        *,
        namespace: str = "global",
        implementation: str | None = None,
        step_overrides: tuple[OverrideLayer, ...] = (),
    ) -> tuple[ResolvedTarget | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve a tool or subworkflow reference from a 0.0.1 workflow."""

    def resolve_inline_cwl(
        self,
        raw_cwl: Mapping[str, Any],
        name: str,
        span: diagnostics.SourceSpan,
    ) -> tuple[ResolvedTarget | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve an inline CWL `run:` mapping inside a 0.0.1 step."""

    def list_converters(self, span: diagnostics.SourceSpan) -> tuple[ConverterSpec, ...]:
        """List available `insert_steps_automatically_*` converters in deterministic name order."""


class _MangledSource:
    """Legacy CWL mangled outputSource parser (`<wf>__step__<n>__<name>/<port>`)."""

    _MANGLED_RE = re.compile(r"^(?:.+__)?step__(\d+)__([^/]+)/(.+)$")

    @classmethod
    def parse(cls, raw: str) -> tuple[int | None, str | None, str] | None:
        if (m := cls._MANGLED_RE.match(raw.strip())) is not None:
            return int(m.group(1)), m.group(2), m.group(3)
        if "/" in raw:
            step_name, port = raw.split("/", 1)
            return None, step_name.strip(), port.strip()
        return None


def _has_errors(diags: list[diagnostics.Diagnostic] | tuple[diagnostics.Diagnostic, ...]) -> bool:
    return any(d.severity is diagnostics.Severity.ERROR for d in diags)


def _opt_inner(typ: types.Type) -> types.Type | None:
    if types.is_opt(typ):
        return typ.arms["Some"]
    return None


def _fresh_ident(base: str, used: set[str]) -> str:
    clean = sanitize_ident(base)
    cand = clean
    idx = 2
    while cand in used:
        cand = f"{clean}_{idx}"
        idx += 1
    used.add(cand)
    return cand


def _output_rank(step: StepNode) -> int:
    if not step.scatter:
        return 0
    return len(step.scatter) if step.scatter_method == "nested_crossproduct" else 1


def _step_port_type(port: PortMeta, step: StepNode, is_output: bool) -> types.Type:
    rank = _output_rank(step) if is_output else (1 if port.name in step.scatter else 0)
    cur = port.typ
    for _ in range(rank):
        cur = types.ListT(cur)
    return cur


def _step_id(step: StepNode) -> str:
    return sanitize_ident(f"s{step.index}_{step.step_id}")


def _step_var(step: StepNode) -> str:
    return f"_step_{_step_id(step)}"


def _project_step_port(step_var: str, port_name: str, step: StepNode) -> abt.Expr:
    rank = _output_rank(step)
    if rank == 0:
        return abt.FieldExpr(abt.Var(step_var), port_name)

    def wrap(inner_var: str, depth: int) -> abt.Expr:
        if depth == 0:
            return abt.FieldExpr(abt.Var(inner_var), port_name)
        nxt = f"__p{depth}"
        return abt.MapExpr(nxt, wrap(nxt, depth - 1), abt.Var(inner_var))

    return wrap(step_var, rank)


def kernel_port_metas(target: ResolvedTarget) -> tuple[tuple[PortMeta, ...], tuple[PortMeta, ...]]:
    """Build `(inputs, outputs)` `PortMeta` tuples for a resolved tool or subworkflow."""
    obj = target.kernel
    if isinstance(obj, abt.Workflow):
        lifted_by_name = {n: m for n, m, _ in target.child_graph.lifted_inputs} if target.child_graph else {}
        promoted_by_name = {n: m for n, _, _, m in target.child_graph.promoted_outputs} if target.child_graph else {}
        in_metas: list[PortMeta] = []
        for p in obj.inputs:
            required = not (types.is_opt(p.typ) or p.default is not None)
            if (lm := lifted_by_name.get(p.name)) is not None:
                in_metas.append(replace(lm, typ=p.typ, required=required))
            else:
                in_metas.append(PortMeta(p.name, p.typ, target.in_formats.get(p.name, ()), required, (), p.name))
        out_metas = tuple(
            promoted_by_name[oname]
            if oname in promoted_by_name
            else PortMeta(oname, ot, target.out_formats.get(oname, ()), True, (), oname)
            for oname, ot in statics.check_workflow(obj).output_types.items()
        )
        return tuple(in_metas), out_metas

    in_list = tuple(
        PortMeta(
            p.name,
            p.typ,
            target.in_formats.get(p.name, ()),
            not (types.is_opt(p.typ) or p.default is not None),
            (),
            p.name,
        )
        for p in obj.inputs
    )
    out_list = tuple(
        PortMeta(o.name, o.typ, target.out_formats.get(o.name, ()), True, (), o.name)
        for o in obj.outputs
    )
    return in_list, out_list


def _extract_path_loc(
    raw: Any,
    expected_class: str,
    base_dir: Path | None,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> tuple[str, str]:
    """Extract `(loc, basename)` from a CWL path string or `{class, path|location}` mapping."""
    custom_basename: str | None = None
    if isinstance(raw, Mapping):
        cls = raw.get("class")
        if cls is not None and cls != expected_class:
            diags.append(diag_err(
                diagnostics.Code.E203,
                f"Expected {expected_class} literal, got class {cls!r}",
                f"Provide a {expected_class} path or `{{class: {expected_class}, path: ...}}`.",
                span,
            ))
            return "", ""
        raw_loc = raw.get("location") or raw.get("path")
        if not isinstance(raw_loc, str) or not raw_loc:
            diags.append(diag_err(
                diagnostics.Code.E203,
                f"Expected {expected_class} literal with 'location' or 'path'",
                f"Supply `path:` or `location:` on the {expected_class} mapping.",
                span,
            ))
            return "", ""
        loc = raw_loc
        if isinstance(raw.get("basename"), str) and raw["basename"]:
            custom_basename = raw["basename"]
    elif isinstance(raw, str):
        loc = raw
    else:
        diags.append(diag_err(
            diagnostics.Code.E203,
            f"Expected {expected_class} path or mapping, got {type(raw).__name__}",
            f"Supply a path string or `{{class: {expected_class}, path: ...}}`.",
            span,
        ))
        return "", ""

    if loc and "://" not in loc and not Path(loc).is_absolute() and base_dir is not None:
        loc = str((base_dir / loc).resolve())
    return loc, custom_basename or Path(loc).name


def _sum_arm_affinity(raw: Any, arm_t: types.Type) -> int:
    """Rank union arms by Python/YAML literal affinity (lower wins)."""
    match raw:
        case bool():
            return 0 if isinstance(arm_t, types.BoolT) else (2 if isinstance(arm_t, types.StringT) else 4)
        case int():
            match arm_t:
                case types.IntT():
                    return 0
                case types.FloatT():
                    return 1
                case types.StringT():
                    return 3
                case _:
                    return 4
        case float():
            return 0 if isinstance(arm_t, types.FloatT) else (3 if isinstance(arm_t, types.StringT) else 4)
        case Mapping():
            cls = raw.get("class")
            match arm_t:
                case types.FileT() if cls == "File":
                    return 0
                case types.DirT() if cls == "Directory":
                    return 0
                case types.RecordT():
                    return 1
                case types.MapT():
                    return 2
                case types.FileT() | types.DirT():
                    return 4
                case _:
                    return 3
        case list():
            return 0 if isinstance(arm_t, types.ListT) else 4
        case str():
            match arm_t:
                case types.SumT() if types.is_enum(arm_t) and raw in arm_t.arms:
                    return 0
                case types.StringT():
                    return 1
                case types.FileT() | types.DirT():
                    return 4
                case _:
                    return 2
        case _:
            return 3


def _parse_literal_val(
    raw: Any,
    expected: types.Type,
    base_dir: Path | None,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> abt.Val:
    """Convert a Python literal from `!ii` or YAML scalar into a typed Kernel `abt.Val`."""
    match expected:
        case types.SumT() if types.is_opt(expected):
            if raw is None:
                return abt.InjVal("Null", abt.UNIT_VAL)
            return abt.InjVal("Some", _parse_literal_val(raw, expected.arms["Some"], base_dir, span, diags))
        case types.AnyT():
            match raw:
                case bool():
                    return abt.DynVal(abt.BoolVal(raw))
                case int():
                    return abt.DynVal(abt.IntVal(raw))
                case float() if math.isfinite(raw):
                    return abt.DynVal(abt.FloatVal(raw))
                case str():
                    return abt.DynVal(abt.StringVal(raw))
                case _:
                    return abt.DynVal(abt.StringVal(json.dumps(raw, sort_keys=True)))
        case types.StringT():
            text = json.dumps(raw, sort_keys=True) if isinstance(raw, (dict, list)) else str(raw)
            return abt.StringVal(text)
        case types.BoolT():
            if isinstance(raw, bool):
                return abt.BoolVal(raw)
            if isinstance(raw, str) and raw.lower() in {"true", "false"}:
                return abt.BoolVal(raw.lower() == "true")
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Expected Bool literal, got {type(raw).__name__}", "Supply `true` or `false`.", span))
            return abt.BoolVal(False)
        case types.IntT():
            if isinstance(raw, int) and not isinstance(raw, bool):
                return abt.IntVal(raw)
            if isinstance(raw, str):
                with contextlib.suppress(ValueError):
                    return abt.IntVal(int(raw))
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Expected Int literal, got {raw!r}", "Supply an integer literal.", span))
            return abt.IntVal(0)
        case types.FloatT():
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                return abt.FloatVal(float(raw))
            if isinstance(raw, str):
                with contextlib.suppress(ValueError):
                    parsed_f = float(raw)
                    if math.isfinite(parsed_f):
                        return abt.FloatVal(parsed_f)
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Expected Float literal, got {raw!r}", "Supply a numeric literal.", span))
            return abt.FloatVal(0.0)
        case types.FileT():
            loc, basename = _extract_path_loc(raw, "File", base_dir, span, diags)
            comps = tuple((s, abt.FileVal(f"{loc}{s}", f"{basename}{s}", "")) for s in sorted(expected.companions))
            return abt.FileVal(loc, basename, "", expected.default_fmt, expected.enc, comps)
        case types.DirT():
            loc, _ = _extract_path_loc(raw, "Directory", base_dir, span, diags)
            return abt.DirVal(loc, (), expected.fmt)
        case types.ListT(elem):
            if not isinstance(raw, list):
                diags.append(diag_err(diagnostics.Code.E203,
                             f"Expected list literal for {expected}, got scalar {raw!r}", "Wrap the value in a list or drop it from `scatter:`.", span))
                return abt.ListVal(())
            return abt.ListVal(tuple(_parse_literal_val(it, elem, base_dir, span, diags) for it in raw))
        case types.MapT(val_t):
            if isinstance(raw, dict):
                entries = tuple(
                    (str(k), _parse_literal_val(v, val_t, base_dir, span, diags))
                    for k, v in sorted(raw.items())
                )
                return abt.MapVal(entries)
            return abt.MapVal(())
        case types.SumT():
            if types.is_enum(expected):
                if isinstance(raw, str) and raw in expected.arms:
                    return abt.InjVal(raw, abt.UNIT_VAL)
                allowed = ", ".join(expected.arms)
                diags.append(diag_err(
                    diagnostics.Code.E203,
                    f"Invalid enum value {raw!r}; expected one of: {allowed}",
                    f"Use one of: {allowed}.",
                    span,
                ))
                return abt.InjVal(next(iter(expected.arms)), abt.UNIT_VAL)
            ranked_arms = sorted(expected.arms.items(), key=lambda pair: _sum_arm_affinity(raw, pair[1]))
            for arm_lbl, arm_t in ranked_arms:
                probe: list[diagnostics.Diagnostic] = []
                cand = _parse_literal_val(raw, arm_t, base_dir, span, probe)
                if not probe:
                    return abt.InjVal(arm_lbl, cand)
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Literal {raw!r} does not match any arm of {expected}", "Provide a value matching a union arm.", span))
            first_lbl, first_t = next(iter(expected.arms.items()))
            return abt.InjVal(first_lbl, _parse_literal_val(raw, first_t, base_dir, span, []))
        case types.RecordT(items):
            if not items:
                if raw is None or (isinstance(raw, dict) and not raw):
                    return abt.UNIT_VAL
                diags.append(diag_err(
                    diagnostics.Code.E203,
                    f"Expected null or empty mapping for Unit, got {raw!r}",
                    "Pass `null` or `{}`.",
                    span,
                ))
                return abt.UNIT_VAL
            if isinstance(raw, dict):
                return abt.RecordVal(
                    tuple((fn, _parse_literal_val(raw.get(fn), ft, base_dir, span, diags)) for fn, ft in items)
                )
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Expected mapping literal for record, got {type(raw).__name__}", "Provide a YAML mapping.", span))
            return abt.RecordVal(tuple((fn, _parse_literal_val(None, ft, base_dir, span, [])) for fn, ft in items))
    return abt.DynVal(abt.StringVal(str(raw)))


def _literal_to_expr(
    raw: Any,
    expected: types.Type,
    base_dir: Path | None,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> abt.Expr:
    """Convert a Python literal from `!ii` or YAML scalar into a typed Kernel `abt.Expr`."""
    return abt.Lit(_parse_literal_val(raw, expected, base_dir, span, diags), expected)


def _coerce(
    expr: abt.Expr,
    actual: types.Type,
    target: types.Type,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
    depth: int = 0,
) -> abt.Expr:
    """Coerce `expr : actual` to `target` per §3.2 and quarantined legacy boundary rules."""
    if actual == target:
        return expr
    if isinstance(target, types.AnyT):
        return abt.BoxExpr(expr)
    if isinstance(actual, types.AnyT):
        return abt.UnboxExpr(expr, target)
    if types.refines(actual, target):
        return abt.WidenExpr(expr, target)
    match (actual, target):
        case (types.FileT(), types.FileT()) | (types.DirT(), types.DirT()):
            return abt.UnboxExpr(abt.BoxExpr(expr), target)
        case (_, types.SumT()) if types.is_opt(target):
            src_inner = types.opt_elem(actual)
            dst_inner = target.arms["Some"]
            if src_inner is None:
                return abt.InjExpr("Some", _coerce(expr, actual, dst_inner, span, diags, depth + 1), target)
            v_var = f"__opt_v{depth}"
            u_var = f"__opt_u{depth}"
            return abt.CaseExpr(
                expr,
                (
                    abt.CaseArm(
                        "Some",
                        v_var,
                        abt.InjExpr("Some", _coerce(abt.Var(v_var), src_inner,
                                    dst_inner, span, diags, depth + 1), target),
                    ),
                    abt.CaseArm("Null", u_var, abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL, types.UNIT), target)),
                ),
            )
        case (types.SumT(), _) if types.is_opt(actual):
            v_var = f"__opt_v{depth}"
            u_var = f"__opt_u{depth}"
            return abt.CaseExpr(
                expr,
                (
                    abt.CaseArm("Some", v_var, _coerce(abt.Var(v_var),
                                actual.arms["Some"], target, span, diags, depth + 1)),
                    abt.CaseArm("Null", u_var, abt.UnboxExpr(abt.BoxExpr(abt.Lit(abt.UNIT_VAL, types.UNIT)), target)),
                ),
            )
        case (_, types.SumT()) if not isinstance(actual, types.SumT):
            for arm_lbl, arm_t in target.arms.items():
                if arm_t == actual or types.refines(actual, arm_t):
                    return abt.InjExpr(arm_lbl, _coerce(expr, actual, arm_t, span, diags, depth + 1), target)
                if isinstance(arm_t, types.FileT) and isinstance(actual, types.FileT):
                    return abt.InjExpr(arm_lbl, _coerce(expr, actual, arm_t, span, diags, depth + 1), target)
        case (types.ListT(a_elem), types.ListT(t_elem)):
            c_var = f"__co{depth}"
            return abt.MapExpr(c_var, _coerce(abt.Var(c_var), a_elem, t_elem, span, diags, depth + 1), expr)
    diags.append(
        diag_err(
            diagnostics.Code.E203,
            f"Incompatible legacy edge: cannot feed {actual} into {target}",
            "Check port types or add a conversion step.",
            span,
        )
    )
    return abt.UnboxExpr(abt.BoxExpr(expr), target)


def _select_implementation(
    doc: LegacyDoc, requested: str | None, diags: list[diagnostics.Diagnostic]
) -> tuple[LegacyDoc, tuple[OverrideLayer, ...]]:
    if not doc.meta.implementations:
        doc_layers: tuple[OverrideLayer, ...] = (doc.meta.step_overrides,) if doc.meta.step_overrides else ()
        return doc, doc_layers
    chosen = requested or doc.meta.implementation or doc.meta.default_implementation
    if not chosen:
        diags.append(diag_err(diagnostics.Code.E102, "Legacy workflow declares `wic: implementations:` without `default_implementation:`",
                     "Specify `default_implementation:` or select an implementation.", doc.span))
        return doc, ()
    branch = doc.meta.implementations.get(chosen)
    if branch is None:
        avail = ", ".join(sorted(doc.meta.implementations))
        diags.append(diag_err(diagnostics.Code.E104,
                     f"Unknown legacy implementation {chosen!r}", f"Choose one of: {avail}.", doc.span))
        return doc, ()
    merged_meta = replace(
        branch.meta,
        namespace=doc.meta.namespace or branch.meta.namespace,
        step_overrides=(),
        title=branch.meta.title if branch.meta.title is not None else doc.meta.title,
    )
    active = LegacyDoc(
        doc.path,
        doc.inputs or branch.inputs,
        doc.outputs or branch.outputs,
        branch.steps,
        merged_meta,
        dict(doc.namespaces) | dict(branch.namespaces),
        doc.span,
    )
    layers = tuple(layer for layer in (branch.meta.step_overrides, doc.meta.step_overrides) if layer)
    return active, layers


def _apply_step_overrides(
    steps: tuple[LegacyStep, ...],
    layers: tuple[OverrideLayer, ...],
    diags: list[diagnostics.Diagnostic],
) -> tuple[tuple[LegacyStep, ...], dict[int, tuple[OverrideLayer, ...]]]:
    """Apply layered `wic: steps:` overrides by exact `step_id`, bare before positional per layer."""
    by_index = {s.index: s for s in steps}
    counts = Counter(s.step_id for s in steps)
    unique_index = {s.step_id: s.index for s in steps if counts[s.step_id] == 1}
    cur_steps = {s.index: s for s in steps}
    nested_map: dict[int, list[OverrideLayer]] = {}

    for layer in layers:
        matched: list[tuple[int, LegacyStepOverride]] = []
        for ov in layer:
            if ov.index is None:
                target_idx = unique_index.get(ov.name)
                if target_idx is not None:
                    matched.append((target_idx, ov))
                    continue
                count = counts[ov.name]
                if count == 0:
                    reason = f"no step is called {ov.name!r}"
                else:
                    reason = f"{ov.name!r} names {count} steps; write (index, {ov.name})"
                diags.append(diagnostics.Diagnostic(
                    diagnostics.Severity.NOTE,
                    diagnostics.Code.E201,
                    f"Ignored `wic: steps:` key {ov.name!r}: {reason}",
                    span=ov.span,
                ))
                continue

            target = by_index.get(ov.index)
            if target is not None and target.step_id == ov.name:
                matched.append((target.index, ov))
                continue
            if target is None:
                noun = "step" if len(steps) == 1 else "steps"
                reason = f"there is no step {ov.index}; the workflow has {len(steps)} {noun}"
            else:
                reason = f"step {ov.index} is {target.step_id!r}; write ({ov.index}, {target.step_id})"
            diags.append(diagnostics.Diagnostic(
                diagnostics.Severity.NOTE,
                diagnostics.Code.E201,
                f"Ignored `wic: steps:` key ({ov.index}, {ov.name}): {reason}",
                span=ov.span,
            ))

        matched.sort(key=lambda pair: pair[1].index is not None)
        for target_idx, ov in matched:
            step = cur_steps[target_idx]
            cur_steps[target_idx] = replace(
                step,
                inputs=dict(step.inputs) | ov.in_overrides,
                anchors=dict(step.anchors) | ov.out_overrides,
                namespace=ov.namespace if ov.namespace is not None else step.namespace,
                implementation=ov.implementation if ov.implementation is not None else step.implementation,
                inference_rules=dict(step.inference_rules) | ov.inference_rules,
                title=ov.title if ov.title is not None else step.title,
            )
            if ov.nested_steps:
                nested_map.setdefault(target_idx, []).append(ov.nested_steps)

    updated = tuple(cur_steps[s.index] for s in steps)
    return updated, {k: tuple(v) for k, v in nested_map.items()}


def _resolve_target_ports(port_key: str, step: StepNode, resolved: ResolvedTarget) -> tuple[str, ...]:
    direct = {p.name for p in step.inputs}
    if port_key in direct:
        return (port_key,)
    if (san := sanitize_ident(port_key)) in direct:
        return (san,)
    if port_key in resolved.input_aliases:
        return tuple(p for p in resolved.input_aliases[port_key] if p in direct)
    return tuple(p.name for p in step.inputs if p.origin_port == port_key)


class _WorkflowBuilder:
    """Stateful single-level builder linking anchors, inputs, inference, and Kernel emission."""

    def __init__(self, active: LegacyDoc, resolver: LegacyResolver, policy: InferencePolicy, is_root: bool) -> None:
        self.active = active
        self.resolver = resolver
        self.policy = policy
        self.is_root = is_root
        raw_path = Path(active.path) if active.path else None
        if raw_path is not None and (raw_path.is_absolute() or raw_path.exists()):
            self.base_dir: Path | None = raw_path.resolve().parent
        else:
            self.base_dir = None
        self.wf_name = sanitize_ident(Path(active.path).stem or "workflow")
        self.diags: list[diagnostics.Diagnostic] = []
        self.used_inputs: set[str] = set()
        self.wf_input_decls: dict[str, abt.PortDecl] = {}
        self.wf_input_formats: dict[str, tuple[str, ...]] = {}
        self.legacy_input_to_kernel: dict[str, str] = {}
        self.input_aliases: dict[str, list[str]] = {}
        self.step_nodes: list[StepNode] = []
        self.anchor_defs: dict[str, tuple[int, str, PortMeta]] = {}
        self.explicit_anchors: set[str] = set()
        self.needed_anchors: dict[str, tuple[str, diagnostics.SourceSpan]] = {}
        self.explicit_edges: list[GraphEdge] = []
        self.explicit_exprs: dict[tuple[int, str], tuple[abt.Expr, types.Type, diagnostics.SourceSpan]] = {}
        self.bound_inputs: set[tuple[int, str]] = set()
        self.wf_input_relays: dict[str, list[tuple[int, str]]] = {}

    def register_wf_input(
        self, legacy_name: str, typ: types.Type, formats: tuple[str, ...], default_raw: Any, span: diagnostics.SourceSpan
    ) -> str:
        if legacy_name in self.legacy_input_to_kernel:
            return self.legacy_input_to_kernel[legacy_name]
        kname = _fresh_ident(legacy_name, self.used_inputs)
        self.legacy_input_to_kernel[legacy_name] = kname
        if isinstance(default_raw, abt.InjVal):
            default_val: abt.Val | None = default_raw
        elif default_raw is not None:
            default_val = _parse_literal_val(default_raw, typ, self.base_dir, span, self.diags)
        else:
            default_val = None
        self.wf_input_decls[kname] = abt.PortDecl(kname, typ, default=default_val)
        self.wf_input_formats[kname] = formats
        self.input_aliases.setdefault(legacy_name, []).append(kname)
        return kname

    def _lookup_wf_input(self, name: str, span: diagnostics.SourceSpan) -> str | None:
        kname = self.legacy_input_to_kernel.get(name)
        if kname is None:
            self.diags.append(diag_err(
                diagnostics.Code.E201,
                f"Unknown workflow input {name!r}",
                f"Declare {name!r} under top-level `inputs:`.",
                span,
            ))
            return None
        return kname

    def _define_anchor(
        self, anchor_name: str, step_idx: int, port_name: str, meta: PortMeta, span: diagnostics.SourceSpan
    ) -> None:
        if anchor_name in self.explicit_anchors:
            self.diags.append(diag_err(
                diagnostics.Code.E202,
                f"Duplicate anchor '!& {anchor_name}'",
                "Use a unique anchor name for each `!&` definition.",
                span,
            ))
            return
        self.explicit_anchors.add(anchor_name)
        self.anchor_defs[anchor_name] = (step_idx, port_name, meta)

    def _find_earlier_step(self, name: str) -> StepNode | None:
        for s in reversed(self.step_nodes):
            if s.step_id == name or Path(s.step_id).stem == name:
                return s
        return None

    def _resolve_step_port(self, ref: StepPortRef) -> tuple[StepNode, PortMeta] | None:
        match_step = self._find_earlier_step(ref.step)
        if match_step is None:
            self.diags.append(diag_err(
                diagnostics.Code.E201,
                f"Unknown upstream step {ref.step!r}",
                "Reference an earlier step or `!&`/`!*` anchor.",
                ref.span,
            ))
            return None
        out_meta = next((o for o in match_step.outputs if o.name == ref.port), None)
        if out_meta is None:
            out_meta = next((o for o in reversed(match_step.outputs) if o.origin_port == ref.port), None)
        if out_meta is None:
            self.diags.append(diag_err(
                diagnostics.Code.E201,
                f"Step {ref.step!r} has no output {ref.port!r}",
                "Check the step output port name.",
                ref.span,
            ))
            return None
        return match_step, out_meta

    def _need_anchor(self, anchor_name: str, expected_t: types.Type, formats: tuple[str, ...], span: diagnostics.SourceSpan) -> str:
        if anchor_name in self.needed_anchors:
            return self.needed_anchors[anchor_name][0]
        kname = self.register_wf_input(f"anchor_{anchor_name}", expected_t, formats, None, span)
        self.needed_anchors[anchor_name] = (kname, span)
        return kname

    def _resolve_scalar(
        self,
        lval: LegacyValue,
        expected_t: types.Type,
        formats: tuple[str, ...],
        node: StepNode,
        pmeta: PortMeta,
        *,
        as_edge: bool,
    ) -> tuple[abt.Expr, types.Type, diagnostics.SourceSpan] | None:
        """Resolve one scalar `LegacyValue`; when `as_edge=True`, step links append to `explicit_edges`."""
        match lval:
            case InlineLiteral(value, span):
                base_dir = None if pmeta.name in abt.writable_output_dir_ports(node.target) else self.base_dir
                return _literal_to_expr(value, expected_t, base_dir, span, self.diags), expected_t, span
            case InputRef(name, span):
                kname = self._lookup_wf_input(name, span)
                if kname is None:
                    return None
                self.wf_input_relays.setdefault(kname, []).append((node.index, pmeta.name))
                return abt.Var(kname), self.wf_input_decls[kname].typ, span
            case AnchorRef(name, span):
                if name in self.anchor_defs:
                    src_idx, src_port, src_meta = self.anchor_defs[name]
                    if as_edge:
                        self.explicit_edges.append(GraphEdge(src_idx, src_port, node.index, pmeta.name, False, span))
                        return None
                    src_step = next(s for s in self.step_nodes if s.index == src_idx)
                    return (
                        _project_step_port(_step_var(src_step), src_port, src_step),
                        _step_port_type(src_meta, src_step, True),
                        span,
                    )
                kname = self._need_anchor(name, expected_t, formats, span)
                self.wf_input_relays.setdefault(kname, []).append((node.index, pmeta.name))
                return abt.Var(kname), self.wf_input_decls[kname].typ, span
            case StepPortRef():
                resolved = self._resolve_step_port(lval)
                if resolved is None:
                    return None
                src_step, out_meta = resolved
                if as_edge:
                    self.explicit_edges.append(
                        GraphEdge(src_step.index, out_meta.name, node.index, pmeta.name, False, lval.span)
                    )
                    return None
                return (
                    _project_step_port(_step_var(src_step), out_meta.name, src_step),
                    _step_port_type(out_meta, src_step, True),
                    lval.span,
                )
            case _:
                self.diags.append(diag_err(
                    diagnostics.Code.E203,
                    f"Nested list literal cannot feed {pmeta.name!r}",
                    "Pass a flat list of scalar values or references.",
                    node.span or self.active.span,
                ))
                return None

    def _bind_value(self, lval: LegacyValue, node: StepNode, pmeta: PortMeta, expected_t: types.Type) -> None:
        if isinstance(lval, tuple):
            self._bind_list_value(lval, node, pmeta, expected_t)
            return
        edge_count = len(self.explicit_edges)
        resolved = self._resolve_scalar(lval, expected_t, pmeta.formats, node, pmeta, as_edge=True)
        if resolved is not None:
            self.explicit_exprs[(node.index, pmeta.name)] = resolved
            self.bound_inputs.add((node.index, pmeta.name))
        elif len(self.explicit_edges) > edge_count:
            self.bound_inputs.add((node.index, pmeta.name))

    def _bind_list_value(self, items: tuple[LegacyValue, ...], node: StepNode, pmeta: PortMeta, expected_t: types.Type) -> None:
        span = node.span or self.active.span
        opt_inner = _opt_inner(expected_t)
        list_t = opt_inner if opt_inner is not None else expected_t
        if not isinstance(list_t, types.ListT):
            self.diags.append(diag_err(
                diagnostics.Code.E203, f"List value cannot feed non-list input {pmeta.name!r}", "Pass a scalar or scatter over this input.", span))
            return
        elem_t = list_t.elem
        elem_exprs: list[abt.Expr] = []
        for item in items:
            resolved = self._resolve_scalar(item, elem_t, (), node, pmeta, as_edge=False)
            if resolved is not None:
                expr, actual_t, ispan = resolved
                elem_exprs.append(_coerce(expr, actual_t, elem_t, ispan, self.diags))
        list_expr: abt.Expr = abt.ListExpr(tuple(elem_exprs), elem_t)
        if types.is_opt(expected_t):
            list_expr = abt.InjExpr("Some", list_expr, expected_t)
        self.explicit_exprs[(node.index, pmeta.name)] = (list_expr, expected_t, span)
        self.bound_inputs.add((node.index, pmeta.name))

    def _add_step(self, raw_step: LegacyStep, sub_overrides: tuple[OverrideLayer, ...]) -> None:
        if raw_step.target == "cwl_subinterpreter":
            self.diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E301,
                    f"legacy real-time step {raw_step.step_id!r} (`cwl_subinterpreter`) has been removed",
                    fix="Attach a runner-neutral `Watch` via `RunConfig.watch(Watch(...))` or `--watch <file.yml>`.",
                    span=raw_step.span,
                    locator=diagnostics.Locator(workflow=self.wf_name, step_id=raw_step.step_id),
                )
            )
            return
        if raw_step.inline_run is not None:
            res, r_diags = self.resolver.resolve_inline_cwl(raw_step.inline_run, raw_step.step_id, raw_step.span)
        else:
            ns = raw_step.namespace or self.active.meta.namespace or "global"
            res, r_diags = self.resolver.resolve_legacy_target(
                raw_step.target,
                raw_step.span,
                namespace=ns,
                implementation=raw_step.implementation,
                step_overrides=sub_overrides,
            )
        self.diags.extend(r_diags)
        if res is None:
            return
        if res.is_v02:
            self.diags.append(
                diag_err(
                    diagnostics.Code.E207,
                    f"Legacy 0.0.1 workflow cannot call 0.2.0 target {raw_step.target!r}",
                    "Upgrade the calling workflow to 0.2.0 (`workflow:`) or call a 0.0.1 / `.cwl` target.",
                    raw_step.span,
                )
            )
            return

        in_metas, out_metas = kernel_port_metas(res)
        step_title = raw_step.title if raw_step.title is not None else res.title
        node = StepNode(
            raw_step.index,
            raw_step.step_id,
            res.kernel,
            in_metas,
            out_metas,
            raw_step.scatter,
            raw_step.scatter_method,
            res.child_graph,
            tuple(raw_step.inference_rules.items()),
            False,
            raw_step.span,
            step_title,
        )
        in_by_name = {p.name: p for p in node.inputs}
        out_by_name = {p.name: p for p in node.outputs}

        for anchor_name, child_port in res.needed_anchors.items():
            if child_port not in in_by_name:
                continue
            if anchor_name in self.anchor_defs:
                src_idx, src_port, _ = self.anchor_defs[anchor_name]
                self.explicit_edges.append(GraphEdge(src_idx, src_port, node.index, child_port, False, raw_step.span))
            else:
                pmeta = in_by_name[child_port]
                kname = self._need_anchor(anchor_name, _step_port_type(
                    pmeta, node, False), pmeta.formats, raw_step.span)
                self.explicit_exprs[(node.index, child_port)] = (
                    abt.Var(kname), self.wf_input_decls[kname].typ, raw_step.span)
                self.wf_input_relays.setdefault(kname, []).append((node.index, child_port))
            self.bound_inputs.add((node.index, child_port))

        for raw_port, lval in raw_step.inputs.items():
            matched = _resolve_target_ports(raw_port, node, res)
            if not matched:
                self.diags.append(diag_err(
                    diagnostics.Code.E201, f"Unknown input port {raw_port!r} on step {raw_step.step_id!r}", f"Use a port declared on {raw_step.target!r}.", raw_step.span))
                continue
            for pname in matched:
                pmeta = in_by_name[pname]
                self._bind_value(lval, node, pmeta, _step_port_type(pmeta, node, False))

        self.step_nodes.append(node)
        for out_port, anchor_name in raw_step.anchors.items():
            if out_port in out_by_name:
                self._define_anchor(anchor_name, node.index, out_port, out_by_name[out_port], raw_step.span)
            elif (san_out := sanitize_ident(out_port)) in out_by_name:
                self._define_anchor(anchor_name, node.index, san_out, out_by_name[san_out], raw_step.span)
            elif by_origin := [o for o in node.outputs if o.origin_port == out_port]:
                self._define_anchor(anchor_name, node.index, by_origin[-1].name, by_origin[-1], raw_step.span)
            else:
                self.diags.append(diag_err(
                    diagnostics.Code.E201,
                    f"Unknown output port {out_port!r} on step {raw_step.step_id!r}",
                    f"Use an output port declared on {raw_step.target!r}.",
                    raw_step.span,
                ))
        for anchor_name, promoted_port in res.exported_anchors.items():
            if promoted_port in out_by_name:
                self.anchor_defs[anchor_name] = (node.index, promoted_port, out_by_name[promoted_port])

    def _resolve_explicit_output(self, raw_source: str | None) -> tuple[int, str, PortMeta] | None:
        if not raw_source:
            return None
        if raw_source in self.anchor_defs:
            return self.anchor_defs[raw_source]
        parsed = _MangledSource.parse(raw_source)
        if parsed is None:
            return None
        idx_hint, step_name, port_name = parsed
        step_by_idx = {s.index: s for s in self.step_nodes}
        target_step = step_by_idx.get(idx_hint) if idx_hint is not None else (
            self._find_earlier_step(step_name) if step_name else None)
        if target_step is None:
            return None
        for out in target_step.outputs:
            if out.name == port_name:
                return target_step.index, out.name, out
        for out in reversed(target_step.outputs):
            if out.origin_port == port_name:
                return target_step.index, out.name, out
        return None

    def build(self, steps_raw: tuple[LegacyStep, ...], nested_overrides: Mapping[int, tuple[OverrideLayer, ...]]) -> LegacyBuildResult:
        for idecl in self.active.inputs:
            self.register_wf_input(idecl.name, idecl.typ, idecl.formats, idecl.default, idecl.span)
        for raw_step in steps_raw:
            self._add_step(raw_step, nested_overrides.get(raw_step.index, ()))
        if self.is_root:
            for anchor_name, (_, aspan) in self.needed_anchors.items():
                reason = f"'!* {anchor_name}' is defined after use" if anchor_name in self.anchor_defs else f"'!* {anchor_name}' is undefined"
                self.diags.append(diag_err(diagnostics.Code.E201, reason,
                                  f"Define `out: [port: !& {anchor_name}]` on an earlier step.", aspan))
        if _has_errors(self.diags):
            return LegacyBuildResult(None, None, tuple(self.diags), {}, {}, {})

        initial_promoted: list[tuple[str, int, str, PortMeta]] = []
        step_by_idx = {s.index: s for s in self.step_nodes}
        for odecl in self.active.outputs:
            resolved_out = self._resolve_explicit_output(odecl.source)
            if resolved_out is None:
                self.diags.append(diag_err(
                    diagnostics.Code.E201, f"Cannot resolve outputSource {odecl.source!r}", "Reference an existing `<step>/<port>` or anchor.", odecl.span))
                continue
            src_idx, src_port, src_meta = resolved_out
            out_t = odecl.typ if odecl.typ is not None else _step_port_type(src_meta, step_by_idx[src_idx], True)
            meta = replace(src_meta, name=sanitize_ident(odecl.name),
                           typ=out_t, formats=odecl.formats or src_meta.formats)
            initial_promoted.append((meta.name, src_idx, src_port, meta))

        initial_lifted = tuple(
            (
                kname,
                PortMeta(
                    kname,
                    self.wf_input_decls[kname].typ,
                    self.wf_input_formats.get(kname, ()),
                    not (types.is_opt(self.wf_input_decls[kname].typ)
                         or self.wf_input_decls[kname].default is not None),
                    (),
                    kname,
                ),
                tuple(targets),
            )
            for kname, targets in self.wf_input_relays.items()
        )
        graph = LegacyGraph(
            self.wf_name, self.active.path, tuple(self.step_nodes), tuple(self.explicit_edges), (),
            frozenset(self.bound_inputs), initial_lifted, tuple(initial_promoted), self.active.span,
        )
        converters = self.resolver.list_converters(self.active.span) if self.policy.insert_steps_automatically else ()
        inferred_graph, infer_diags = infer_graph(graph, self.policy, converters)
        self.diags.extend(infer_diags)
        if _has_errors(self.diags):
            return LegacyBuildResult(None, inferred_graph, tuple(self.diags), {}, {}, {})

        existing_relayed = {name for name, _, _ in initial_lifted}
        lifted_sink_to_kname: dict[tuple[int, str], str] = {}
        final_lifted: list[tuple[str, PortMeta, tuple[tuple[int, str], ...]]] = []
        for lifted_name, lifted_meta, lifted_targets in inferred_graph.lifted_inputs:
            if lifted_name in existing_relayed:
                final_lifted.append((lifted_name, lifted_meta, lifted_targets))
                continue
            kname = _fresh_ident(lifted_name, self.used_inputs)
            self.wf_input_decls[kname] = abt.PortDecl(kname, lifted_meta.typ)
            self.wf_input_formats[kname] = lifted_meta.formats
            self.input_aliases.setdefault(lifted_meta.origin_port, []).append(kname)
            for pair in lifted_targets:
                lifted_sink_to_kname[pair] = kname
            final_lifted.append((kname, replace(lifted_meta, name=kname), lifted_targets))

        used_outs: set[str] = set()
        final_promoted: list[tuple[str, int, str, PortMeta]] = []
        src_to_promoted: dict[tuple[int, str], str] = {}
        for raw_out_name, src_idx, src_port, pmeta in inferred_graph.promoted_outputs:
            clean_out = _fresh_ident(raw_out_name, used_outs)
            final_promoted.append((clean_out, src_idx, src_port, replace(pmeta, name=clean_out)))
            src_to_promoted.setdefault((src_idx, src_port), clean_out)

        if not self.is_root:
            inferred_steps = {s.index: s for s in inferred_graph.steps}
            for aname, (si, sp, smeta) in self.anchor_defs.items():
                if (si, sp) not in src_to_promoted:
                    clean_out = _fresh_ident(f"anchor_{aname}", used_outs)
                    src_step = inferred_steps[si]
                    anchor_meta = replace(
                        smeta,
                        name=clean_out,
                        typ=_step_port_type(smeta, src_step, True),
                        leaf_steps=((src_step.step_id, src_step.index), *smeta.leaf_steps),
                        leaf_port=smeta.origin_port,
                    )
                    final_promoted.append((clean_out, si, sp, anchor_meta))
                    src_to_promoted[(si, sp)] = clean_out

        exported_anchors = {
            aname: src_to_promoted[(si, sp)]
            for aname, (si, sp, _) in self.anchor_defs.items()
            if (si, sp) in src_to_promoted
        }
        final_graph = replace(inferred_graph, lifted_inputs=tuple(final_lifted), promoted_outputs=tuple(final_promoted))
        wf = self._emit_kernel(final_graph, lifted_sink_to_kname)
        if _has_errors(self.diags) or wf is None:
            return LegacyBuildResult(None, final_graph, tuple(self.diags), {}, {}, {})
        return LegacyBuildResult(
            wf,
            final_graph,
            tuple(self.diags),
            exported_anchors,
            {k: v[0] for k, v in self.needed_anchors.items()},
            {k: tuple(dict.fromkeys(v)) for k, v in self.input_aliases.items()},
            self.active.meta.title,
        )

    def _emit_kernel(self, graph: LegacyGraph, lifted_sink_to_kname: Mapping[tuple[int, str], str]) -> abt.Workflow | None:
        step_by_idx = {s.index: s for s in graph.steps}
        edge_by_sink = {(e.dst_index, e.dst_port): e for e in (*graph.explicit_edges, *graph.inferred_edges)}
        bindings: list[abt.Binding] = []

        for step in graph.steps:
            call_args: dict[str, abt.Expr] = {}
            scatter_lists: list[tuple[str, abt.Expr]] = []
            unbox_bindings: list[abt.Binding] = []
            for port in step.inputs:
                key = (step.index, port.name)
                expected_t = _step_port_type(port, step, False)
                arg_expr: abt.Expr | None = None
                arg_type: types.Type | None = None
                arg_span = port.span or step.span or graph.span
                if key in edge_by_sink:
                    edge = edge_by_sink[key]
                    src_step = step_by_idx[edge.src_index]
                    src_meta = next(o for o in src_step.outputs if o.name == edge.src_port)
                    arg_expr = _project_step_port(_step_var(src_step), edge.src_port, src_step)
                    arg_type = _step_port_type(src_meta, src_step, True)
                    arg_span = edge.span or arg_span
                elif key in self.explicit_exprs:
                    arg_expr, arg_type, arg_span = self.explicit_exprs[key]
                elif key in lifted_sink_to_kname:
                    kname = lifted_sink_to_kname[key]
                    arg_expr = abt.Var(kname)
                    arg_type = self.wf_input_decls[kname].typ

                if arg_expr is None or arg_type is None:
                    decl = next((p for p in step.target.inputs if p.name == port.name), None)
                    if decl is not None:
                        if decl.default is not None:
                            call_args[port.name] = abt.Lit(decl.default, decl.typ)
                        elif types.is_opt(decl.typ):
                            call_args[port.name] = abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL, types.UNIT), decl.typ)
                    continue

                coerced = _coerce(arg_expr, arg_type, expected_t, arg_span, self.diags)
                coerced = _unbox_step(coerced, f"{_step_id(step)}_{port.name}", unbox_bindings)
                if port.name in step.scatter:
                    scatter_lists.append((port.name, coerced))
                else:
                    call_args[port.name] = coerced

            if scatter_lists:
                scatter_order = {name: i for i, name in enumerate(step.scatter)}
                scatter_lists.sort(key=lambda pair: scatter_order[pair[0]])
            step_expr = self._wrap_scatter(step, call_args, scatter_lists)
            inferred_ports = frozenset(
                p.name for p in step.inputs
                if (e := edge_by_sink.get((step.index, p.name))) is not None and e.inferred
            )
            origin = _StepSite(step.step_id, step.index, inferred_ports, step.synthesized, step.span)
            meta = abt.StepMeta(_step_id(step), origin=origin, title=step.title)
            flattens = 0
            if step.scatter_method == "flat_crossproduct" and len(scatter_lists) > 1:
                flattens = len(scatter_lists) - 1
            bindings.extend(unbox_bindings)
            bindings.extend(_flattened(_step_var(step), step_expr, meta, flattens))

        out_fields: list[tuple[str, abt.Expr]] = []
        for out_name, src_idx, src_port, pmeta in graph.promoted_outputs:
            src_step = step_by_idx[src_idx]
            src_meta = next(o for o in src_step.outputs if o.name == src_port)
            raw_expr = _project_step_port(_step_var(src_step), src_port, src_step)
            out_fields.append((out_name, _coerce(raw_expr, _step_port_type(
                src_meta, src_step, True), pmeta.typ, graph.span, self.diags)))
        if _has_errors(self.diags):
            return None
        return bind_step_outputs(abt.Workflow(
            self.wf_name,
            tuple(self.wf_input_decls.values()),
            tuple(bindings),
            tuple(out_fields),
            title=self.active.meta.title,
        ))

    @staticmethod
    def _wrap_scatter(step: StepNode, call_args: Mapping[str, abt.Expr], scatter_lists: list[tuple[str, abt.Expr]]) -> abt.Expr:
        if not step.scatter:
            return abt.CallExpr(step.target, tuple(call_args.items()))
        if len(scatter_lists) == 1:
            sc_port, sc_expr = scatter_lists[0]
            item_var = f"__sc_{step.index}"
            body = abt.CallExpr(step.target, tuple((dict(call_args) | {sc_port: abt.Var(item_var)}).items()))
            return abt.MapExpr(item_var, body, sc_expr)
        if step.scatter_method in ("nested_crossproduct", "flat_crossproduct"):
            vars_list = [f"__sc_{step.index}_{i}" for i in range(len(scatter_lists))]
            body_args = dict(call_args) | {sp: abt.Var(v) for (sp, _), v in zip(scatter_lists, vars_list)}
            cur: abt.Expr = abt.CallExpr(step.target, tuple(body_args.items()))
            for (_, sc_expr), v in reversed(list(zip(scatter_lists, vars_list))):
                cur = abt.MapExpr(v, cur, sc_expr)
            return cur
        tup_var = f"__sc_{step.index}"
        combined = abt.ZipExpr(tuple(sc_expr for _, sc_expr in scatter_lists))
        body_args = dict(call_args) | {sp: abt.FieldExpr(abt.Var(tup_var), f"_{i}")
                                       for i, (sp, _) in enumerate(scatter_lists)}
        return abt.MapExpr(tup_var, abt.CallExpr(step.target, tuple(body_args.items())), combined)


def _unbox_step(expr: abt.Expr, name: str, bindings: list[abt.Binding]) -> abt.Expr:
    """An unbox is a step of its own, as in 0.2.0, and so is the box it opens; `bindings` gets them."""
    if not isinstance(expr, abt.UnboxExpr):
        return expr
    value = expr.expr
    if isinstance(value, abt.BoxExpr):
        bindings.append(abt.Binding(f"{name}_box", value, abt.StepMeta(f"{name}_box")))
        value = abt.Var(f"{name}_box")
    bindings.append(abt.Binding(f"{name}_unbox", abt.UnboxExpr(value, expr.to_type), abt.StepMeta(f"{name}_unbox")))
    return abt.Var(f"{name}_unbox")


def _flattened(step_var: str, loop: abt.Expr, meta: abt.StepMeta, flattens: int) -> list[abt.Binding]:
    """Bind a loop in a loop, then flatten it `flattens` times; the loop keeps the step's site, the last its name."""
    if flattens == 0:
        return [abt.Binding(step_var, loop, meta)]
    bindings = [abt.Binding(f"{meta.step_id}_loop", loop, replace(meta, step_id=f"{meta.step_id}_loop"))]
    for depth in range(1, flattens):
        flat_id = f"{meta.step_id}_flat{depth}"
        bindings.append(abt.Binding(flat_id, abt.FlattenExpr(abt.Var(bindings[-1].var)), abt.StepMeta(flat_id)))
    bindings.append(abt.Binding(step_var, abt.FlattenExpr(abt.Var(bindings[-1].var)), abt.StepMeta(meta.step_id)))
    return bindings


def build_legacy_workflow(
    doc: LegacyDoc,
    resolver: LegacyResolver,
    *,
    policy: InferencePolicy | None = None,
    implementation: str | None = None,
    step_overrides: tuple[OverrideLayer, ...] = (),
    is_root: bool = True,
) -> LegacyBuildResult:
    """Resolve, link, infer, and elaborate a parsed 0.0.1 `LegacyDoc` into a Kernel `abt.Workflow`."""
    sel_diags: list[diagnostics.Diagnostic] = []
    active, doc_layers = _select_implementation(doc, implementation, sel_diags)
    if _has_errors(sel_diags):
        return LegacyBuildResult(None, None, tuple(sel_diags), {}, {}, {})
    all_layers = (*doc_layers, *step_overrides)
    steps_raw, nested_overrides = _apply_step_overrides(active.steps, all_layers, sel_diags)
    builder = _WorkflowBuilder(active, resolver, policy or InferencePolicy(), is_root)
    res = builder.build(steps_raw, nested_overrides)
    return replace(res, diagnostics=(*sel_diags, *res.diagnostics))


def load_legacy_wic(
    text: str,
    path: str,
    resolver: LegacyResolver,
    *,
    policy: InferencePolicy | None = None,
    implementation: str | None = None,
    step_overrides: tuple[OverrideLayer, ...] = (),
    is_root: bool = True,
) -> LegacyBuildResult:
    """Parse and elaborate a 0.0.1 `.wic` text document into a Kernel `abt.Workflow`."""
    doc, parse_diags = parse_legacy_wic(text, path=path)
    if doc is None or _has_errors(parse_diags):
        return LegacyBuildResult(None, None, parse_diags, {}, {}, {})
    res = build_legacy_workflow(
        doc,
        resolver,
        policy=policy,
        implementation=implementation,
        step_overrides=step_overrides,
        is_root=is_root,
    )
    return replace(res, diagnostics=(*parse_diags, *res.diagnostics))
