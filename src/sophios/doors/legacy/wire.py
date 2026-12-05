"""Legacy 0.0.1 composition, anchor linking, override application, and Kernel Workflow elaboration."""
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
from typing import Any, Protocol

from sophios import diagnostics
from sophios.doors.protocols import sanitize_ident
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
    "ResolvedTarget",
    "build_legacy_workflow",
    "kernel_port_metas",
    "load_legacy_wic",
]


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
    has_default: Mapping[str, bool] = field(default_factory=dict)
    input_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    is_v02: bool = False


@dataclass(frozen=True, slots=True)
class LegacyBuildResult:
    """Result of compiling a 0.0.1 document into a Kernel `Workflow` plus legacy graph metadata."""

    workflow: abt.Workflow | None
    graph: LegacyGraph | None
    diagnostics: tuple[diagnostics.Diagnostic, ...]
    exported_anchors: Mapping[str, str]
    needed_anchors: Mapping[str, str]
    input_aliases: Mapping[str, tuple[str, ...]]


class LegacyResolver(Protocol):
    """Cross-dialect resolver interface consumed by `doors/legacy/wire.py`."""

    def resolve_legacy_target(
        self,
        ref: str,
        span: diagnostics.SourceSpan,
        *,
        namespace: str = "global",
        implementation: str | None = None,
        step_overrides: tuple[LegacyStepOverride, ...] = (),
    ) -> tuple[ResolvedTarget | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve a tool or subworkflow reference from a 0.0.1 workflow."""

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
    if isinstance(typ, types.SumT) and types.is_opt(typ):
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
        in_metas = tuple(
            lifted_by_name[p.name]
            if p.name in lifted_by_name
            else PortMeta(p.name, p.typ, target.in_formats.get(p.name, ()), not (types.is_opt(p.typ) or p.default is not None), (), p.name)
            for p in obj.inputs
        )
        out_metas = tuple(
            promoted_by_name[oname]
            if oname in promoted_by_name
            else PortMeta(oname, ot, target.out_formats.get(oname, ()), True, (), oname)
            for oname, ot in statics.check_workflow(obj).output_types.items()
        )
        return in_metas, out_metas

    in_list = tuple(
        PortMeta(
            p.name,
            p.typ,
            target.in_formats.get(p.name, ()),
            not (types.is_opt(p.typ) or p.default is not None or target.has_default.get(p.name, False)),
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


def _literal_to_expr(
    raw: Any, expected: types.Type, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> abt.Expr:
    """Convert a Python literal from `!ii` or YAML scalar into a typed Kernel `abt.Expr`."""
    if isinstance(expected, types.SumT) and types.is_opt(expected):
        if raw is None:
            return abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL, types.UNIT), expected)
        return abt.InjExpr("Some", _literal_to_expr(raw, expected.arms["Some"], span, diags), expected)
    if isinstance(expected, types.AnyT):
        if isinstance(raw, bool):
            return abt.BoxExpr(abt.Lit(abt.BoolVal(raw), types.BOOL))
        if isinstance(raw, int):
            return abt.BoxExpr(abt.Lit(abt.IntVal(raw), types.INT))
        if isinstance(raw, float):
            return abt.BoxExpr(abt.Lit(abt.FloatVal(raw), types.FLOAT))
        text = raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True)
        return abt.BoxExpr(abt.Lit(abt.StringVal(text), types.STRING))
    if isinstance(expected, types.StringT):
        text = json.dumps(raw, sort_keys=True) if isinstance(raw, (dict, list)) else str(raw)
        return abt.Lit(abt.StringVal(text), types.STRING)
    if isinstance(expected, types.BoolT):
        if isinstance(raw, bool):
            return abt.Lit(abt.BoolVal(raw), types.BOOL)
        if isinstance(raw, str) and raw.lower() in {"true", "false"}:
            return abt.Lit(abt.BoolVal(raw.lower() == "true"), types.BOOL)
        diags.append(diag_err(diagnostics.Code.E203,
                     f"Expected Bool literal, got {type(raw).__name__}", "Supply `true` or `false`.", span))
        return abt.Lit(abt.BoolVal(False), types.BOOL)
    if isinstance(expected, types.IntT):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return abt.Lit(abt.IntVal(raw), types.INT)
        if isinstance(raw, str):
            try:
                return abt.Lit(abt.IntVal(int(raw)), types.INT)
            except ValueError:
                pass
        diags.append(diag_err(diagnostics.Code.E203,
                     f"Expected Int literal, got {raw!r}", "Supply an integer literal.", span))
        return abt.Lit(abt.IntVal(0), types.INT)
    if isinstance(expected, types.FloatT):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return abt.Lit(abt.FloatVal(float(raw)), types.FLOAT)
        if isinstance(raw, str):
            try:
                return abt.Lit(abt.FloatVal(float(raw)), types.FLOAT)
            except ValueError:
                pass
        diags.append(diag_err(diagnostics.Code.E203,
                     f"Expected Float literal, got {raw!r}", "Supply a numeric literal.", span))
        return abt.Lit(abt.FloatVal(0.0), types.FLOAT)
    if isinstance(expected, types.FileT):
        loc = str(raw)
        return abt.Lit(abt.FileVal(loc, Path(loc).name, "", expected.fmt), expected)
    if isinstance(expected, types.DirT):
        return abt.Lit(abt.DirVal(str(raw), (), expected.fmt), expected)
    if isinstance(expected, types.ListT):
        if not isinstance(raw, list):
            diags.append(diag_err(diagnostics.Code.E203,
                         f"Expected list literal for {expected}, got scalar {raw!r}", "Wrap the value in a list or drop it from `scatter:`.", span))
            return abt.ListExpr((), expected.elem)
        return abt.ListExpr(tuple(_literal_to_expr(it, expected.elem, span, diags) for it in raw), expected.elem)
    if isinstance(expected, types.MapT):
        if isinstance(raw, dict):
            entries = tuple((str(k), _literal_to_val(v, expected.value, span, diags)) for k, v in sorted(raw.items()))
            return abt.Lit(abt.MapVal(entries), expected)
        return abt.Lit(abt.MapVal(()), expected)
    if isinstance(expected, types.SumT):
        if types.is_enum(expected) and isinstance(raw, str) and raw in expected.arms:
            return abt.InjExpr(raw, abt.Lit(abt.UNIT_VAL, types.UNIT), expected)
        for arm_lbl, arm_t in expected.arms.items():
            probe: list[diagnostics.Diagnostic] = []
            cand = _literal_to_expr(raw, arm_t, span, probe)
            if not probe:
                return abt.InjExpr(arm_lbl, cand, expected)
        diags.append(diag_err(diagnostics.Code.E203,
                     f"Literal {raw!r} does not match any arm of {expected}", "Provide a value matching a union arm.", span))
        first_lbl, first_t = next(iter(expected.arms.items()))
        return abt.InjExpr(first_lbl, _literal_to_expr(raw, first_t, span, []), expected)
    if isinstance(expected, types.RecordT):
        if isinstance(raw, dict):
            return abt.RecordExpr(tuple((fn, _literal_to_expr(raw.get(fn), ft, span, diags)) for fn, ft in expected.items))
        diags.append(diag_err(diagnostics.Code.E203,
                     f"Expected mapping literal for record, got {type(raw).__name__}", "Provide a YAML mapping.", span))
        return abt.RecordExpr(())
    return abt.BoxExpr(abt.Lit(abt.StringVal(str(raw)), types.STRING))


def _literal_to_val(
    raw: Any, expected: types.Type, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> abt.Val:
    expr = _literal_to_expr(raw, expected, span, diags)
    if isinstance(expr, abt.Lit):
        return expr.value
    if isinstance(expr, abt.BoxExpr) and isinstance(expr.expr, abt.Lit):
        return abt.DynVal(expr.expr.value)
    return abt.StringVal(str(raw))


def _coerce(
    expr: abt.Expr, actual: types.Type, target: types.Type, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> abt.Expr:
    """Coerce `expr : actual` to `target` per §3.2 (allowing legacy `unbox` on untyped/format boundaries)."""
    if actual == target:
        return expr
    if isinstance(target, types.AnyT):
        return abt.BoxExpr(expr)
    if isinstance(actual, types.AnyT):
        return abt.UnboxExpr(expr, target)
    if isinstance(actual, types.IntT) and isinstance(target, types.FloatT):
        return abt.WidenExpr(expr, types.FLOAT)
    if isinstance(actual, types.FileT) and isinstance(target, types.FileT):
        return abt.WidenExpr(expr, types.FileT()) if target.fmt is None else abt.UnboxExpr(abt.BoxExpr(expr), target)
    if isinstance(actual, types.DirT) and isinstance(target, types.DirT):
        return abt.WidenExpr(expr, types.DirT()) if target.fmt is None else abt.UnboxExpr(abt.BoxExpr(expr), target)
    if isinstance(target, types.SumT) and types.is_opt(target):
        if _opt_inner(actual) is None:
            return abt.InjExpr("Some", _coerce(expr, actual, target.arms["Some"], span, diags), target)
        return abt.UnboxExpr(abt.BoxExpr(expr), target)
    if _opt_inner(actual) is not None:
        return abt.UnboxExpr(abt.BoxExpr(expr), target)
    if isinstance(target, types.SumT) and not isinstance(actual, types.SumT):
        for arm_lbl, arm_t in target.arms.items():
            if arm_t == actual:
                return abt.InjExpr(arm_lbl, expr, target)
            if isinstance(arm_t, types.FileT) and isinstance(actual, types.FileT):
                return abt.InjExpr(arm_lbl, _coerce(expr, actual, arm_t, span, diags), target)
    if isinstance(actual, types.ListT) and isinstance(target, types.ListT):
        return abt.MapExpr("__co", _coerce(abt.Var("__co"), actual.elem, target.elem, span, diags), expr)
    diags.append(diag_err(diagnostics.Code.E203,
                 f"Incompatible legacy edge: cannot feed {actual} into {target}", "Check port types or add a conversion step.", span))
    return abt.UnboxExpr(abt.BoxExpr(expr), target)


def _select_implementation(doc: LegacyDoc, requested: str | None, diags: list[diagnostics.Diagnostic]) -> LegacyDoc:
    if not doc.meta.implementations:
        return doc
    chosen = requested or doc.meta.implementation or doc.meta.default_implementation
    if not chosen:
        diags.append(diag_err(diagnostics.Code.E102, "Legacy workflow declares `wic: implementations:` without `default_implementation:`",
                     "Specify `default_implementation:` or select an implementation.", doc.span))
        return doc
    branch = doc.meta.implementations.get(chosen)
    if branch is None:
        avail = ", ".join(sorted(doc.meta.implementations))
        diags.append(diag_err(diagnostics.Code.E104,
                     f"Unknown legacy implementation {chosen!r}", f"Choose one of: {avail}.", doc.span))
        return doc
    merged_meta = replace(
        branch.meta,
        namespace=doc.meta.namespace or branch.meta.namespace,
        step_overrides=(*branch.meta.step_overrides, *doc.meta.step_overrides),
    )
    return LegacyDoc(
        doc.path,
        doc.inputs or branch.inputs,
        doc.outputs or branch.outputs,
        branch.steps,
        merged_meta,
        dict(doc.namespaces) | dict(branch.namespaces),
        doc.span,
    )


def _apply_step_overrides(
    steps: tuple[LegacyStep, ...], overrides: tuple[LegacyStepOverride, ...]
) -> tuple[tuple[LegacyStep, ...], dict[int, tuple[LegacyStepOverride, ...]]]:
    nested_map: dict[int, list[LegacyStepOverride]] = {}
    updated: list[LegacyStep] = []
    for step in steps:
        cur_in = dict(step.inputs)
        cur_anchors = dict(step.anchors)
        cur_ns = step.namespace
        cur_impl = step.implementation
        cur_inf = dict(step.inference_rules)
        names = {step.step_id, step.target, Path(step.step_id).stem, Path(step.target).stem}
        for ov in overrides:
            if ov.index != step.index or ov.name not in names:
                continue
            cur_in.update(ov.in_overrides)
            cur_anchors.update(ov.out_overrides)
            cur_inf.update(ov.inference_rules)
            if ov.namespace is not None:
                cur_ns = ov.namespace
            if ov.implementation is not None:
                cur_impl = ov.implementation
            if ov.nested_steps:
                nested_map.setdefault(step.index, []).extend(ov.nested_steps)
        updated.append(replace(step, inputs=cur_in, anchors=cur_anchors, namespace=cur_ns,
                       implementation=cur_impl, inference_rules=cur_inf))
    return tuple(updated), {k: tuple(v) for k, v in nested_map.items()}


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
        self.wf_name = sanitize_ident(Path(active.path).stem or "workflow")
        self.diags: list[diagnostics.Diagnostic] = []
        self.used_inputs: set[str] = set()
        self.wf_input_decls: dict[str, abt.PortDecl] = {}
        self.wf_input_formats: dict[str, tuple[str, ...]] = {}
        self.legacy_input_to_kernel: dict[str, str] = {}
        self.input_aliases: dict[str, list[str]] = {}
        self.step_nodes: list[StepNode] = []
        self.anchor_defs: dict[str, tuple[int, str, PortMeta]] = {}
        self.needed_anchors: dict[str, tuple[str, diagnostics.SourceSpan]] = {}
        self.explicit_edges: list[GraphEdge] = []
        self.explicit_exprs: dict[tuple[int, str], tuple[abt.Expr, types.Type, diagnostics.SourceSpan]] = {}
        self.bound_inputs: set[tuple[int, str]] = set()
        self.wf_input_relays: dict[str, list[tuple[int, str]]] = {}

    def register_wf_input(
        self, legacy_name: str, typ: types.Type, formats: tuple[str, ...], has_default: bool, default_raw: Any, span: diagnostics.SourceSpan
    ) -> str:
        if legacy_name in self.legacy_input_to_kernel:
            return self.legacy_input_to_kernel[legacy_name]
        kname = _fresh_ident(legacy_name, self.used_inputs)
        self.legacy_input_to_kernel[legacy_name] = kname
        default_val = _literal_to_val(default_raw, typ, span,
                                      self.diags) if has_default and default_raw is not None else None
        self.wf_input_decls[kname] = abt.PortDecl(kname, typ, default=default_val)
        self.wf_input_formats[kname] = formats
        self.input_aliases.setdefault(legacy_name, []).append(kname)
        return kname

    def _find_earlier_step(self, name: str) -> StepNode | None:
        for s in reversed(self.step_nodes):
            if s.step_id == name or Path(s.step_id).stem == name:
                return s
        return None

    def _need_anchor(self, anchor_name: str, expected_t: types.Type, formats: tuple[str, ...], span: diagnostics.SourceSpan) -> str:
        if anchor_name in self.needed_anchors:
            return self.needed_anchors[anchor_name][0]
        kname = self.register_wf_input(f"anchor_{anchor_name}", expected_t, formats, False, None, span)
        self.needed_anchors[anchor_name] = (kname, span)
        return kname

    def _bind_value(self, lval: LegacyValue, node: StepNode, pmeta: PortMeta, expected_t: types.Type) -> None:
        if isinstance(lval, InlineLiteral):
            expr = _literal_to_expr(lval.value, expected_t, lval.span, self.diags)
            self.explicit_exprs[(node.index, pmeta.name)] = (expr, expected_t, lval.span)
            self.bound_inputs.add((node.index, pmeta.name))
            return
        if isinstance(lval, AnchorRef):
            if lval.name in self.anchor_defs:
                src_idx, src_port, _ = self.anchor_defs[lval.name]
                self.explicit_edges.append(GraphEdge(src_idx, src_port, node.index, pmeta.name, False, lval.span))
            else:
                kname = self._need_anchor(lval.name, expected_t, pmeta.formats, lval.span)
                self.explicit_exprs[(node.index, pmeta.name)] = (
                    abt.Var(kname), self.wf_input_decls[kname].typ, lval.span)
                self.wf_input_relays.setdefault(kname, []).append((node.index, pmeta.name))
            self.bound_inputs.add((node.index, pmeta.name))
            return
        if isinstance(lval, InputRef):
            kname = self.register_wf_input(lval.name, expected_t, pmeta.formats, False, None, lval.span)
            self.explicit_exprs[(node.index, pmeta.name)] = (abt.Var(kname), self.wf_input_decls[kname].typ, lval.span)
            self.bound_inputs.add((node.index, pmeta.name))
            self.wf_input_relays.setdefault(kname, []).append((node.index, pmeta.name))
            return
        if isinstance(lval, StepPortRef):
            match_step = self._find_earlier_step(lval.step)
            if match_step is None:
                self.diags.append(diag_err(
                    diagnostics.Code.E201, f"Unknown upstream step {lval.step!r}", "Reference an earlier step or `!&`/`!*` anchor.", lval.span))
                return
            out_port = next((o.name for o in match_step.outputs if o.name == lval.port), None)
            if out_port is None:
                out_port = next((o.name for o in reversed(match_step.outputs) if o.origin_port == lval.port), None)
            if out_port is None:
                self.diags.append(diag_err(
                    diagnostics.Code.E201, f"Step {lval.step!r} has no output {lval.port!r}", "Check the step output port name.", lval.span))
                return
            self.explicit_edges.append(GraphEdge(match_step.index, out_port, node.index, pmeta.name, False, lval.span))
            self.bound_inputs.add((node.index, pmeta.name))
            return
        self._bind_list_value(lval, node, pmeta, expected_t)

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
            if isinstance(item, InlineLiteral):
                elem_exprs.append(_literal_to_expr(item.value, elem_t, item.span, self.diags))
            elif isinstance(item, InputRef):
                kname = self.register_wf_input(item.name, elem_t, (), False, None, item.span)
                elem_exprs.append(
                    _coerce(abt.Var(kname), self.wf_input_decls[kname].typ, elem_t, item.span, self.diags))
                self.wf_input_relays.setdefault(kname, []).append((node.index, pmeta.name))
            elif isinstance(item, AnchorRef):
                if item.name in self.anchor_defs:
                    src_idx, src_port, src_meta = self.anchor_defs[item.name]
                    src_step = next(s for s in self.step_nodes if s.index == src_idx)
                    ref_expr = _project_step_port(f"__step_{src_idx}", src_port, src_step)
                    elem_exprs.append(_coerce(ref_expr, _step_port_type(
                        src_meta, src_step, True), elem_t, item.span, self.diags))
                else:
                    kname = self._need_anchor(item.name, elem_t, (), item.span)
                    elem_exprs.append(
                        _coerce(abt.Var(kname), self.wf_input_decls[kname].typ, elem_t, item.span, self.diags))
            else:
                elem_exprs.append(_literal_to_expr(str(item), elem_t, span, self.diags))
        list_expr: abt.Expr = abt.ListExpr(tuple(elem_exprs), elem_t)
        if isinstance(expected_t, types.SumT) and types.is_opt(expected_t):
            list_expr = abt.InjExpr("Some", list_expr, expected_t)
        self.explicit_exprs[(node.index, pmeta.name)] = (list_expr, expected_t, span)
        self.bound_inputs.add((node.index, pmeta.name))

    def _add_step(self, raw_step: LegacyStep, sub_overrides: tuple[LegacyStepOverride, ...]) -> None:
        if raw_step.target == "cwl_subinterpreter":
            return
        ns = raw_step.namespace or self.active.meta.namespace or "global"
        res, r_diags = self.resolver.resolve_legacy_target(
            raw_step.target, raw_step.span, namespace=ns, implementation=raw_step.implementation, step_overrides=sub_overrides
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
                self.anchor_defs[anchor_name] = (node.index, out_port, out_by_name[out_port])
            elif by_origin := [o for o in node.outputs if o.origin_port == out_port]:
                self.anchor_defs[anchor_name] = (node.index, by_origin[-1].name, by_origin[-1])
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

    def build(self, steps_raw: tuple[LegacyStep, ...], nested_overrides: Mapping[int, tuple[LegacyStepOverride, ...]]) -> LegacyBuildResult:
        for idecl in self.active.inputs:
            self.register_wf_input(idecl.name, idecl.typ, idecl.formats, idecl.has_default, idecl.default, idecl.span)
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
            (kname, PortMeta(kname, self.wf_input_decls[kname].typ, self.wf_input_formats.get(
                kname, ()), True, (), kname), tuple(targets))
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
        )

    def _emit_kernel(self, graph: LegacyGraph, lifted_sink_to_kname: Mapping[tuple[int, str], str]) -> abt.Workflow | None:
        step_by_idx = {s.index: s for s in graph.steps}
        step_var_by_idx = {s.index: f"__step_{s.index}" for s in graph.steps}
        edge_by_sink = {(e.dst_index, e.dst_port): e for e in (*graph.explicit_edges, *graph.inferred_edges)}
        bindings: list[abt.Binding] = []

        for step in graph.steps:
            call_args: dict[str, abt.Expr] = {}
            scatter_lists: list[tuple[str, abt.Expr]] = []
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
                    arg_expr = _project_step_port(step_var_by_idx[edge.src_index], edge.src_port, src_step)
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
                        elif isinstance(decl.typ, types.SumT) and types.is_opt(decl.typ):
                            call_args[port.name] = abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL, types.UNIT), decl.typ)
                        else:
                            call_args[port.name] = abt.UnboxExpr(abt.BoxExpr(
                                abt.Lit(abt.UNIT_VAL, types.UNIT)), decl.typ)
                    continue

                coerced = _coerce(arg_expr, arg_type, expected_t, arg_span, self.diags)
                if port.name in step.scatter:
                    scatter_lists.append((port.name, coerced))
                else:
                    call_args[port.name] = coerced

            step_expr = self._wrap_scatter(step, call_args, scatter_lists)
            bindings.append(abt.Binding(step_var_by_idx[step.index], step_expr,
                            abt.StepMeta(sanitize_ident(f"s{step.index}_{step.step_id}"))))

        out_fields: list[tuple[str, abt.Expr]] = []
        for out_name, src_idx, src_port, pmeta in graph.promoted_outputs:
            src_step = step_by_idx[src_idx]
            src_meta = next(o for o in src_step.outputs if o.name == src_port)
            raw_expr = _project_step_port(step_var_by_idx[src_idx], src_port, src_step)
            out_fields.append((out_name, _coerce(raw_expr, _step_port_type(
                src_meta, src_step, True), pmeta.typ, graph.span, self.diags)))
        if _has_errors(self.diags):
            return None
        return abt.Workflow(self.wf_name, tuple(self.wf_input_decls.values()), tuple(bindings), tuple(out_fields))

    @staticmethod
    def _wrap_scatter(step: StepNode, call_args: Mapping[str, abt.Expr], scatter_lists: list[tuple[str, abt.Expr]]) -> abt.Expr:
        if not step.scatter:
            return abt.CallExpr(step.target, tuple(call_args.items()))
        if len(scatter_lists) == 1:
            sc_port, sc_expr = scatter_lists[0]
            item_var = f"__sc_{step.index}"
            body = abt.CallExpr(step.target, tuple((dict(call_args) | {sc_port: abt.Var(item_var)}).items()))
            return abt.MapExpr(item_var, body, sc_expr)
        if step.scatter_method == "nested_crossproduct":
            vars_list = [f"__sc_{step.index}_{i}" for i in range(len(scatter_lists))]
            body_args = dict(call_args) | {sp: abt.Var(v) for (sp, _), v in zip(scatter_lists, vars_list)}
            cur: abt.Expr = abt.CallExpr(step.target, tuple(body_args.items()))
            for (_, sc_expr), v in reversed(list(zip(scatter_lists, vars_list))):
                cur = abt.MapExpr(v, cur, sc_expr)
            return cur
        tup_var = f"__sc_{step.index}"
        list_exprs = tuple(sc_expr for _, sc_expr in scatter_lists)
        combined: abt.Expr = abt.ProductExpr(
            list_exprs) if step.scatter_method == "flat_crossproduct" else abt.ZipExpr(list_exprs)
        body_args = dict(call_args) | {sp: abt.FieldExpr(abt.Var(tup_var), f"_{i}")
                                       for i, (sp, _) in enumerate(scatter_lists)}
        return abt.MapExpr(tup_var, abt.CallExpr(step.target, tuple(body_args.items())), combined)


def build_legacy_workflow(
    doc: LegacyDoc,
    resolver: LegacyResolver,
    *,
    policy: InferencePolicy | None = None,
    implementation: str | None = None,
    step_overrides: tuple[LegacyStepOverride, ...] = (),
    is_root: bool = True,
) -> LegacyBuildResult:
    """Resolve, link, infer, and elaborate a parsed 0.0.1 `LegacyDoc` into a Kernel `abt.Workflow`."""
    sel_diags: list[diagnostics.Diagnostic] = []
    active = _select_implementation(doc, implementation, sel_diags)
    if _has_errors(sel_diags):
        return LegacyBuildResult(None, None, tuple(sel_diags), {}, {}, {})
    steps_raw, nested_overrides = _apply_step_overrides(active.steps, (*active.meta.step_overrides, *step_overrides))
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
    step_overrides: tuple[LegacyStepOverride, ...] = (),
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
