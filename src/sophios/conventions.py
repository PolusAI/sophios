"""Shared surface and door conventions over Kernel ABTs.

Pure stdlib + `sophios.kernel` only: holds cross-door conventions that sit outside
the normative Kernel specification (step-output binding, in-place writable folders,
POSIX 1..255 exit-code ranges, and Python dotted callable references).
"""
from dataclasses import fields, replace
from typing import Any

from sophios.kernel import abt, types

__all__ = [
    "TOLERATE_ANY_CODES",
    "bind_step_outputs",
    "is_valid_python_fn_ref",
    "tolerate_code_runs",
    "writable_output_dir_ports",
]

TOLERATE_ANY_CODES: frozenset[int] = frozenset(range(1, 256))


def tolerate_code_runs(codes: frozenset[int]) -> tuple[tuple[int, int], ...]:
    """Group sorted POSIX exit codes into maximal inclusive `(lo, hi)` contiguous runs."""
    ordered = sorted(codes)
    if not ordered:
        return ()
    runs: list[tuple[int, int]] = []
    lo = ordered[0]
    hi = ordered[0]
    for code in ordered[1:]:
        if code == hi + 1:
            hi = code
        else:
            runs.append((lo, hi))
            lo = code
            hi = code
    runs.append((lo, hi))
    return tuple(runs)


def is_valid_python_fn_ref(fn_ref: str) -> bool:
    """True iff `fn_ref` is an importable dotted `module.function` Python path (not `__main__`)."""
    parts = fn_ref.split(".")
    return len(parts) >= 2 and parts[0] != "__main__" and all(p.isascii() and p.isidentifier() for p in parts)


def writable_output_dir_ports(task: abt.Task | abt.Workflow) -> set[str]:
    """Return input port names staged writable (`StageInput.writable`) and captured as `DirT` outputs.

    These are the folders a tool writes into; a folder written in place on one keeps its name as written.
    """
    if not isinstance(task, (abt.ExecTask, abt.ScriptTask)):
        return set()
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


def _port_read(expr: abt.Expr, steps: dict[str, str]) -> tuple[str, str] | None:
    """The step a read comes from and the port it reads: `s.port`, through each item of a list and through an option."""
    match expr:
        case abt.FieldExpr(abt.Var(var), port) if var in steps:
            return steps[var], port
        case abt.MapExpr(binder, body, abt.Var(var)) if var in steps:
            inner = _port_read(body, {binder: binder})
            return (steps[var], inner[1]) if inner is not None else None
        case abt.CaseExpr(abt.Var(var), arms) if var in steps:
            some = next((arm for arm in arms if arm.label == "Some"), None)
            if some is None or not isinstance(some.body, abt.InjExpr):
                return None
            inner = _port_read(some.body.payload, {some.binder: some.binder})
            return (steps[var], inner[1]) if inner is not None else None
    return None


def _from_step(read: abt.Expr, step_var: str) -> abt.Expr:
    """`read` taken from the step's own variable rather than a name the workflow gave it."""
    match read:
        case abt.FieldExpr(abt.Var(_), port):
            return abt.FieldExpr(abt.Var(step_var), port)
        case abt.MapExpr(binder, body, abt.Var(_)):
            return abt.MapExpr(binder, body, abt.Var(step_var))
        case abt.CaseExpr(abt.Var(_), arms):
            return abt.CaseExpr(abt.Var(step_var), arms)
    return read


def bind_step_outputs(wf: abt.Workflow) -> abt.Workflow:
    """`wf` with each read of a step's port bound once, right after the step, as an `out:` anchor gives."""
    steps: dict[str, str] = {}
    for b in wf.bindings:
        if isinstance(b.expr, abt.Var) and b.expr.name in steps:
            steps[b.var] = steps[b.expr.name]
        elif _port_read(b.expr, steps) is None:
            steps[b.var] = b.var
    step_ids = {b.var: b.meta.step_id for b in wf.bindings}
    taken = {b.var for b in wf.bindings} | {p.name for p in wf.inputs}
    port_vars: dict[tuple[str, str], str] = {}
    made: dict[str, list[abt.Binding]] = {}

    def port_var(read: tuple[str, str], expr: abt.Expr) -> str:
        if read not in port_vars:
            step_var, port = read
            name = f"_out_{step_ids[step_var]}_{port}"
            while name in taken:
                name += "_"
            taken.add(name)
            port_vars[read] = name
            meta = abt.StepMeta(f"{step_ids[step_var]}.{port}")
            made.setdefault(step_var, []).append(abt.Binding(name, _from_step(expr, step_var), meta))
        return port_vars[read]

    def rewrite(node: Any, scope: dict[str, str]) -> Any:
        """`node` with its port reads bound; `scope` is the steps visible here, less any name a binder shadows."""
        read = _port_read(node, scope) if isinstance(node, abt.Expr.__value__) else None
        if read is not None:
            return abt.Var(port_var(read, node))
        if isinstance(node, abt.PField) and isinstance(node.target, abt.PVar) and node.target.name in scope:
            step_var = scope[node.target.name]
            return abt.PVar(port_var((step_var, node.field), abt.FieldExpr(abt.Var(step_var), node.field)))
        if isinstance(node, (abt.CaseArm, abt.MapExpr, abt.LoopExpr)):
            inner = {name: step for name, step in scope.items() if name != node.binder}
            parts: dict[str, Any] = {}
            for field in fields(node):
                part_scope = inner if field.name in ("body", "until") else scope
                parts[field.name] = rewrite(getattr(node, field.name), part_scope)
            return type(node)(**parts)
        return abt.map_children(node, lambda child: rewrite(child, scope))

    kept: list[abt.Binding] = []
    for b in wf.bindings:
        read = _port_read(b.expr, steps)
        if read is not None and read not in port_vars:
            port_vars[read] = b.var
            kept.append(replace(b, expr=_from_step(b.expr, read[0])))
        else:
            kept.append(replace(b, expr=rewrite(b.expr, steps)))
    outputs = tuple((name, rewrite(expr, steps)) for name, expr in wf.outputs)
    read_vars = set().union(*(abt.free_vars_expr(b.expr) for b in kept), *(abt.free_vars_expr(e) for _, e in outputs))
    bindings: list[abt.Binding] = []
    for b in kept:
        is_alias = isinstance(b.expr, abt.Var) and b.expr.name in steps and b.var not in read_vars
        if not is_alias:
            bindings.append(b)
        bindings.extend(made.get(b.var, ()))
    return replace(wf, bindings=tuple(bindings), outputs=outputs)
