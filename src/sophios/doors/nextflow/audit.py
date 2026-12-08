"""Stage-3 capability audit, container scan, and compute-service output folder analysis for Nextflow."""
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import assert_never

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from .codec import NF_MAX_SAFE_INT, check_nf_service_type, check_nf_type, nf_diag

__all__ = [
    "OPAQUE_PROC_RE",
    "OPAQUE_WF_RE",
    "any_container",
    "audit_workflow",
    "find_service_output_folders",
    "writable_output_dir_ports",
]

OPAQUE_PROC_RE = re.compile(r"(?m)^\s*process\s+([A-Za-z_][A-Za-z0-9_]*)\b")
OPAQUE_WF_RE = re.compile(r"(?m)^\s*workflow(?:\s+([A-Za-z_][A-Za-z0-9_]*))?\s*\{")


def _audit_val_ints(val: abt.Val, origin: object | None, out: list[diagnostics.Diagnostic]) -> None:
    match val:
        case abt.IntVal(n):
            if not (-NF_MAX_SAFE_INT <= n <= NF_MAX_SAFE_INT):
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Integer literal {n} exceeds Nextflow 64-bit signed Long domain (±{NF_MAX_SAFE_INT})",
                        "Use an integer within ±(2^63 - 1).",
                        origin,
                    )
                )
        case abt.ListVal(items):
            for it in items:
                _audit_val_ints(it, origin, out)
        case abt.MapVal(items) | abt.RecordVal(items):
            for _, v in items:
                _audit_val_ints(v, origin, out)
        case abt.InjVal(_, p) | abt.DynVal(p):
            _audit_val_ints(p, origin, out)
        case _:
            pass


def _audit_pred(pred: abt.Pred, origin: object | None, out: list[diagnostics.Diagnostic]) -> None:
    match pred:
        case abt.PLit(val):
            _audit_val_ints(val, origin, out)
        case abt.PVar():
            pass
        case abt.PField(t, _) | abt.PIsTag(t, _) | abt.PNot(t):
            _audit_pred(t, origin, out)
        case abt.PIndex(a, b) | abt.PAnd(a, b) | abt.POr(a, b) | abt.PCmp(_, a, b):
            _audit_pred(a, origin, out)
            _audit_pred(b, origin, out)
        case _:
            assert_never(pred)


def _audit_task(
    task: abt.Task,
    in_map: bool,
    in_gated: bool,
    service: bool,
    origin: object | None,
    out: list[diagnostics.Diagnostic],
) -> None:
    type_chk = check_nf_service_type if service else check_nf_type
    for inp in task.inputs:
        out.extend(type_chk(inp.typ, origin))
        if inp.default is not None:
            _audit_val_ints(inp.default, origin, out)
    for o in task.outputs:
        out.extend(type_chk(o.typ, origin))
    match task:
        case abt.ExecTask() | abt.ScriptTask():
            for o in task.outputs:
                if o.capture is None:
                    out.append(
                        nf_diag(
                            diagnostics.Code.E303,
                            f"Task {task.name!r} output {o.name!r} has no capture specification",
                            "Declare a capture on every ExecTask/ScriptTask output.",
                            origin,
                        )
                    )
            return
        case abt.CodeTask(name):
            out.append(
                nf_diag(
                    diagnostics.Code.E302,
                    f"CodeTask {name!r} is not supported on Nextflow target in 0.8.0",
                    "Wrap the Python callable inside an ExecTask or ScriptTask.",
                    origin,
                )
            )
        case abt.OpaqueTask(name, dialect, payload):
            if dialect != "nextflow":
                out.append(
                    nf_diag(
                        diagnostics.Code.E301,
                        f"Opaque task {name!r} has foreign dialect {dialect!r} (target is 'nextflow')",
                        "Rewrite the task as a portable ExecTask/ScriptTask or compile to its native target.",
                        origin,
                    )
                )
                return
            if not isinstance(payload, Mapping):
                out.append(
                    nf_diag(
                        diagnostics.Code.E301,
                        f"Opaque Nextflow task {name!r} payload must be a Mapping",
                        "Provide {'text': 'process ...'} or bundled module metadata in OpaqueTask.payload.",
                        origin,
                    )
                )
                return
            is_wf = bool(payload.get("is_workflow"))
            has_bundle = (
                isinstance(payload.get("entry_rel"), str)
                and isinstance(payload.get("entry_name"), str)
                and isinstance(payload.get("module_files"), Mapping)
            )
            raw_txt = payload.get("text")
            has_inline_proc = not is_wf and isinstance(raw_txt, str) and OPAQUE_PROC_RE.search(raw_txt) is not None
            has_inline_wf = is_wf and isinstance(raw_txt, str) and OPAQUE_WF_RE.search(raw_txt) is not None
            if not (has_bundle or has_inline_proc or has_inline_wf):
                out.append(
                    nf_diag(
                        diagnostics.Code.E301,
                        f"Opaque Nextflow task {name!r} payload contains no valid DSL2 process or workflow",
                        "Provide a valid DSL2 `process` block or bundled module tree.",
                        origin,
                    )
                )
                return
            if service and has_bundle:
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Single-file Nextflow service mode cannot bundle multi-file opaque module {name!r}",
                        "Use standard `compile()` for multi-file Nextflow modules and subworkflows.",
                        origin,
                    )
                )
            scatter_safe = bool(payload.get("scatter_safe", not is_wf))
            if in_map and not scatter_safe:
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Opaque Nextflow task {name!r} is not order-preserving and cannot be scattered inside Map",
                        "Scatter over a fixed-output process without dynamic `when:`/`optional` channels.",
                        origin,
                    )
                )
            if in_gated and not task.inputs:
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Zero-input opaque Nextflow task {name!r} cannot be gated inside Guard, Case, Choose, or After",
                        "Add a trigger input port or import the process as a portable ExecTask/ScriptTask.",
                        origin,
                    )
                )
        case _:
            assert_never(task)


def _audit_expr(
    expr: abt.Expr,
    in_map: bool,
    in_gated: bool,
    service: bool,
    origin: object | None,
    out: list[diagnostics.Diagnostic],
) -> None:
    type_chk = check_nf_service_type if service else check_nf_type
    match expr:
        case abt.Var():
            return
        case abt.Lit(val, of):
            _audit_val_ints(val, origin, out)
            if of is not None:
                out.extend(type_chk(of, origin))
        case abt.RecordExpr(fields):
            for _, fe in fields:
                _audit_expr(fe, in_map, in_gated, service, origin, out)
        case abt.FieldExpr(t, _) | abt.BoxExpr(t) | abt.FlattenExpr(t) | abt.GroupByExpr(t, _):
            _audit_expr(t, in_map, in_gated, service, origin, out)
        case abt.WidenExpr(t, to_t) | abt.UnboxExpr(t, to_t):
            out.extend(type_chk(to_t, origin))
            _audit_expr(t, in_map, in_gated, service, origin, out)
        case abt.ListExpr(items, elem_t):
            out.extend(type_chk(elem_t, origin))
            for it in items:
                _audit_expr(it, in_map, in_gated, service, origin, out)
        case abt.InjExpr(_, p, as_t):
            out.extend(type_chk(as_t, origin))
            _audit_expr(p, in_map, in_gated, service, origin, out)
        case abt.CallExpr(target, args):
            for _, ae in args:
                _audit_expr(ae, in_map, in_gated, service, origin, out)
            if isinstance(target, abt.Workflow):
                audit_workflow(target, in_map, out, in_gated=in_gated, service=service)
            else:
                _audit_task(target, in_map, in_gated, service, origin, out)
        case abt.CaseExpr(scrut, arms):
            _audit_expr(scrut, in_map, in_gated, service, origin, out)
            for arm in arms:
                _audit_expr(arm.body, in_map, True, service, origin, out)
        case abt.GuardExpr(pred, body):
            _audit_pred(pred, origin, out)
            _audit_expr(body, in_map, True, service, origin, out)
        case abt.ChooseExpr(branches, default):
            for br in branches:
                _audit_pred(br.pred, origin, out)
                _audit_expr(br.body, in_map, True, service, origin, out)
            _audit_expr(default, in_map, True, service, origin, out)
        case abt.TolerateExpr(_, body):
            if not isinstance(body, abt.CallExpr) or isinstance(body.target, abt.Workflow):
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        "Nextflow target requires Tolerate body to be a direct leaf Task call",
                        "Apply tolerate(...) directly to a leaf Task invocation.",
                        origin,
                    )
                )
            elif isinstance(body.target, abt.OpaqueTask):
                out.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Nextflow target cannot wrap opaque task {body.target.name!r} in Tolerate",
                        "Use a portable ExecTask or ScriptTask with tolerate(...).",
                        origin,
                    )
                )
            _audit_expr(body, in_map, in_gated, service, origin, out)
        case abt.AfterExpr(_, body):
            _audit_expr(body, in_map, True, service, origin, out)
        case abt.MapExpr(_, body, over):
            _audit_expr(over, in_map, in_gated, service, origin, out)
            _audit_expr(body, True, in_gated, service, origin, out)
        case abt.ZipExpr(lists) | abt.ProductExpr(lists):
            for le in lists:
                _audit_expr(le, in_map, in_gated, service, origin, out)
        case abt.JoinExpr(l, r, _, _):
            _audit_expr(l, in_map, in_gated, service, origin, out)
            _audit_expr(r, in_map, in_gated, service, origin, out)
        case abt.LoopExpr():
            out.append(
                nf_diag(
                    diagnostics.Code.E302,
                    "LoopExpr is not supported on Nextflow target in 0.8.0",
                    "Unroll bounded iterations or run through a loop-capable driver.",
                    origin,
                )
            )
        case _:
            assert_never(expr)


def _param_camel(key: str) -> str:
    parts = key.split("-")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def audit_workflow(
    wf: abt.Workflow,
    in_map: bool,
    out: list[diagnostics.Diagnostic],
    *,
    in_gated: bool = False,
    service: bool = False,
) -> None:
    """Collect Stage-3 capability and domain diagnostics on `wf`."""
    type_chk = check_nf_service_type if service else check_nf_type
    seen_camel: dict[str, str] = {}
    for inp in wf.inputs:
        out.extend(type_chk(inp.typ))
        if inp.default is not None:
            _audit_val_ints(inp.default, None, out)
        camel = _param_camel(inp.name)
        if camel in seen_camel and seen_camel[camel] != inp.name:
            out.append(
                nf_diag(
                    diagnostics.Code.E303,
                    f"Workflow inputs {seen_camel[camel]!r} and {inp.name!r} collide under Nextflow parameter normalization",
                    "Rename one of the inputs so kebab-case and camelCase spellings are distinct.",
                )
            )
        else:
            seen_camel[camel] = inp.name
    checked = statics.check_workflow(wf)
    for _, ot in checked.output_types.items():
        out.extend(type_chk(ot))
    for b in wf.bindings:
        _audit_expr(b.expr, in_map, in_gated, service, b.meta.origin, out)
    for _, oe in wf.outputs:
        _audit_expr(oe, in_map, in_gated, service, None, out)


def _any_container_expr(expr: abt.Expr) -> bool:
    match expr:
        case abt.CallExpr(target, args):
            if any(_any_container_expr(ae) for _, ae in args):
                return True
            if isinstance(target, abt.Workflow):
                return any_container(target)
            if isinstance(target, abt.ExecTask):
                return target.cmd.container is not None
            if isinstance(target, abt.OpaqueTask):
                if target.container is not None:
                    return True
                return isinstance(target.payload, Mapping) and bool(
                    target.payload.get("has_container") or target.payload.get("process_container")
                )
            return target.container is not None
        case abt.RecordExpr(fields):
            return any(_any_container_expr(fe) for _, fe in fields)
        case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
            return any(_any_container_expr(it) for it in items)
        case (
            abt.FieldExpr(t, _)
            | abt.WidenExpr(t, _)
            | abt.BoxExpr(t)
            | abt.UnboxExpr(t, _)
            | abt.InjExpr(_, t, _)
            | abt.GuardExpr(_, t)
            | abt.TolerateExpr(_, t)
            | abt.AfterExpr(_, t)
            | abt.FlattenExpr(t)
            | abt.GroupByExpr(t, _)
        ):
            return _any_container_expr(t)
        case abt.CaseExpr(s, arms):
            return _any_container_expr(s) or any(_any_container_expr(a.body) for a in arms)
        case abt.ChooseExpr(brs, d):
            return _any_container_expr(d) or any(_any_container_expr(b.body) for b in brs)
        case abt.MapExpr(_, b, o) | abt.JoinExpr(b, o, _, _):
            return _any_container_expr(b) or _any_container_expr(o)
        case _:
            return False


def any_container(wf: abt.Workflow) -> bool:
    """Return True iff any reachable leaf task in `wf` declares a container image."""
    return any(_any_container_expr(b.expr) for b in wf.bindings) or any(
        _any_container_expr(oe) for _, oe in wf.outputs
    )


def writable_output_dir_ports(task: abt.ExecTask | abt.ScriptTask) -> set[str]:
    """Return input port names staged writable (`StageInput.writable`) and captured as `DirT` outputs."""
    writable = {st.port for st in task.stage if isinstance(st, abt.StageInput) and st.writable}
    returned_dirs: set[str] = set()
    for out in task.outputs:
        if isinstance(out.typ, types.DirT):
            tmpl: abt.Template = ()
            if isinstance(out.capture, abt.GlobCapture):
                tmpl = out.capture.pattern
            elif isinstance(out.capture, abt.PathCapture):
                tmpl = out.capture.path
            for part in tmpl:
                if isinstance(part, abt.PortRef):
                    returned_dirs.add(part.port)
    return writable & returned_dirs


@dataclass(frozen=True, slots=True)
class _FieldOrigins:
    fields: Mapping[str, "_Origin"]


type _Origin = frozenset[str] | _FieldOrigins


def _leaf_origins(orig: _Origin) -> frozenset[str]:
    return orig if isinstance(orig, frozenset) else frozenset()


def _merge_origins(items: list[_Origin]) -> _Origin:
    if items and all(isinstance(it, _FieldOrigins) for it in items):
        keys = set().union(*(it.fields.keys() for it in items if isinstance(it, _FieldOrigins)))
        return _FieldOrigins(
            {
                k: _merge_origins(
                    [it.fields[k] for it in items if isinstance(it, _FieldOrigins) and k in it.fields]
                )
                for k in keys
            }
        )
    acc: set[str] = set()
    for it in items:
        acc |= _leaf_origins(it)
    return frozenset(acc)


def find_service_output_folders(wf: abt.Workflow) -> frozenset[str]:
    """Identify workflow Directory/List(Directory) inputs wired to writable returned task Directory ports."""
    found: set[str] = set()

    def walk_wf(sub: abt.Workflow, origins: Mapping[str, _Origin]) -> None:
        cur: dict[str, _Origin] = dict(origins)

        def expr_origins(e: abt.Expr, env_orig: Mapping[str, _Origin]) -> _Origin:
            match e:
                case abt.Var(n):
                    return env_orig.get(n, frozenset())
                case (
                    abt.WidenExpr(inner, _)
                    | abt.AfterExpr(_, inner)
                    | abt.GuardExpr(_, inner)
                    | abt.InjExpr(_, inner, _)
                    | abt.FlattenExpr(inner)
                ):
                    return expr_origins(inner, env_orig)
                case abt.FieldExpr(inner, fld):
                    io = expr_origins(inner, env_orig)
                    return io.fields.get(fld, frozenset()) if isinstance(io, _FieldOrigins) else frozenset()
                case abt.RecordExpr(fields):
                    return _FieldOrigins({fn: expr_origins(fe, env_orig) for fn, fe in fields})
                case abt.ListExpr(items, _):
                    return _merge_origins([expr_origins(it, env_orig) for it in items])
                case abt.ZipExpr(lists) | abt.ProductExpr(lists):
                    return _FieldOrigins({f"_{idx}": expr_origins(le, env_orig) for idx, le in enumerate(lists)})
                case abt.JoinExpr(l, r, _, _):
                    return _FieldOrigins(
                        {"key": frozenset(), "left": expr_origins(l, env_orig), "right": expr_origins(r, env_orig)}
                    )
                case abt.GroupByExpr(inner, _):
                    return _FieldOrigins({"key": frozenset(), "items": expr_origins(inner, env_orig)})
                case abt.BoxExpr(inner) | abt.UnboxExpr(inner, _) | abt.TolerateExpr(_, inner):
                    _ = expr_origins(inner, env_orig)
                    return frozenset()
                case abt.MapExpr(binder, body, over):
                    bo = expr_origins(over, env_orig)
                    return expr_origins(body, dict(env_orig) | {binder: bo})
                case abt.CallExpr(target, args):
                    arg_orig = {an: expr_origins(ae, env_orig) for an, ae in args}
                    if isinstance(target, abt.Workflow):
                        walk_wf(target, arg_orig)
                    elif isinstance(target, (abt.ExecTask, abt.ScriptTask)):
                        for wp in writable_output_dir_ports(target):
                            found.update(_leaf_origins(arg_orig.get(wp, frozenset())))
                    return frozenset()
                case abt.CaseExpr(s, arms):
                    so = expr_origins(s, env_orig)
                    return _merge_origins(
                        [expr_origins(arm.body, dict(env_orig) | {arm.binder: so}) for arm in arms]
                    )
                case abt.ChooseExpr(brs, d):
                    return _merge_origins(
                        [*([expr_origins(br.body, env_orig) for br in brs]), expr_origins(d, env_orig)]
                    )
                case _:
                    return frozenset()

        for b in sub.bindings:
            cur[b.var] = expr_origins(b.expr, cur)
        for _, oe in sub.outputs:
            _ = expr_origins(oe, cur)

    root_origins: dict[str, _Origin] = {}
    for inp in wf.inputs:
        if isinstance(inp.typ, types.DirT) or (
            isinstance(inp.typ, types.ListT) and isinstance(inp.typ.elem, types.DirT)
        ):
            root_origins[inp.name] = frozenset({inp.name})
    walk_wf(wf, root_origins)
    return frozenset(found)
