"""Shared Kernel-to-Kernel lowering for `TolerateExpr` wrapping a sub-`Workflow` call."""
from collections.abc import Callable, Mapping, Sequence
from typing import assert_never

from sophios import diagnostics
from sophios.kernel import abt, statics, types


def _expr_children(expr: abt.Expr) -> tuple[tuple[abt.Expr, ...], Callable[[tuple[abt.Expr, ...]], abt.Expr]]:
    """Return `(children, rebuild)` for any `abt.Expr` (shared by walkers and rewriters)."""
    match expr:
        case abt.Var() | abt.Lit():
            return (), lambda _: expr
        case abt.RecordExpr(items):
            keys = tuple(k for k, _ in items)
            return tuple(v for _, v in items), lambda cs: abt.RecordExpr(tuple(zip(keys, cs)))
        case abt.CallExpr(target, args):
            keys = tuple(k for k, _ in args)
            return tuple(v for _, v in args), lambda cs: abt.CallExpr(target, tuple(zip(keys, cs)))
        case abt.FieldExpr(t, field):
            return (t,), lambda cs: abt.FieldExpr(cs[0], field)
        case abt.ListExpr(items, of):
            return items, lambda cs: abt.ListExpr(cs, of)
        case abt.InjExpr(label, payload, as_type):
            return (payload,), lambda cs: abt.InjExpr(label, cs[0], as_type)
        case abt.WidenExpr(t, to_type):
            return (t,), lambda cs: abt.WidenExpr(cs[0], to_type)
        case abt.BoxExpr(t):
            return (t,), lambda cs: abt.BoxExpr(cs[0])
        case abt.UnboxExpr(t, to_type):
            return (t,), lambda cs: abt.UnboxExpr(cs[0], to_type)
        case abt.CaseExpr(scrut, arms):
            return (scrut, *(a.body for a in arms)), lambda cs: abt.CaseExpr(
                cs[0], tuple(abt.CaseArm(a.label, a.binder, body) for a, body in zip(arms, cs[1:]))
            )
        case abt.GuardExpr(pred, body):
            return (body,), lambda cs: abt.GuardExpr(pred, cs[0])
        case abt.ChooseExpr(branches, default):
            return (*(b.body for b in branches), default), lambda cs: abt.ChooseExpr(
                tuple(abt.ChooseBranch(b.pred, body) for b, body in zip(branches, cs[:-1])), cs[-1]
            )
        case abt.TolerateExpr(codes, body):
            return (body,), lambda cs: abt.TolerateExpr(codes, cs[0])
        case abt.AfterExpr(deps, body):
            return (body,), lambda cs: abt.AfterExpr(deps, cs[0])
        case abt.MapExpr(binder, body, over):
            return (over, body), lambda cs: abt.MapExpr(binder, cs[1], cs[0])
        case abt.ZipExpr(lists):
            return lists, abt.ZipExpr
        case abt.ProductExpr(lists):
            return lists, abt.ProductExpr
        case abt.FlattenExpr(t):
            return (t,), lambda cs: abt.FlattenExpr(cs[0])
        case abt.GroupByExpr(t, key):
            return (t,), lambda cs: abt.GroupByExpr(cs[0], key)
        case abt.JoinExpr(left, right, lk, rk):
            return (left, right), lambda cs: abt.JoinExpr(cs[0], cs[1], lk, rk)
        case abt.LoopExpr(init, max_iters, binder, until, body):
            return (init, body), lambda cs: abt.LoopExpr(cs[0], max_iters, binder, until, cs[1])
        case _:
            assert_never(expr)


def _rename_var_pred(pred: abt.Pred, old: str, new: str) -> abt.Pred:
    match pred:
        case abt.PLit():
            return pred
        case abt.PVar(name):
            return abt.PVar(new if name == old else name)
        case abt.PField(target, field):
            return abt.PField(_rename_var_pred(target, old, new), field)
        case abt.PIndex(target, index):
            return abt.PIndex(_rename_var_pred(target, old, new), _rename_var_pred(index, old, new))
        case abt.PLen(target):
            return abt.PLen(_rename_var_pred(target, old, new))
        case abt.PHas(target, key):
            return abt.PHas(_rename_var_pred(target, old, new), _rename_var_pred(key, old, new))
        case abt.PIsTag(target, label):
            return abt.PIsTag(_rename_var_pred(target, old, new), label)
        case abt.PNot(inner):
            return abt.PNot(_rename_var_pred(inner, old, new))
        case abt.PAnd(left, right):
            return abt.PAnd(_rename_var_pred(left, old, new), _rename_var_pred(right, old, new))
        case abt.POr(left, right):
            return abt.POr(_rename_var_pred(left, old, new), _rename_var_pred(right, old, new))
        case abt.PCmp(op, left, right):
            return abt.PCmp(op, _rename_var_pred(left, old, new), _rename_var_pred(right, old, new))
        case _:
            assert_never(pred)


def _rename_var_expr(expr: abt.Expr, old: str, new: str) -> abt.Expr:
    if old not in abt.free_vars_expr(expr):
        return expr
    match expr:
        case abt.Var(name):
            return abt.Var(new if name == old else name)
        case abt.CaseExpr(scrut, arms):
            new_arms = tuple(
                arm if arm.binder == old else abt.CaseArm(arm.label, arm.binder, _rename_var_expr(arm.body, old, new))
                for arm in arms
            )
            return abt.CaseExpr(_rename_var_expr(scrut, old, new), new_arms)
        case abt.GuardExpr(pred, body):
            return abt.GuardExpr(_rename_var_pred(pred, old, new), _rename_var_expr(body, old, new))
        case abt.ChooseExpr(branches, default):
            new_brs = tuple(
                abt.ChooseBranch(_rename_var_pred(br.pred, old, new), _rename_var_expr(br.body, old, new))
                for br in branches
            )
            return abt.ChooseExpr(new_brs, _rename_var_expr(default, old, new))
        case abt.AfterExpr(deps, body):
            return abt.AfterExpr(tuple(new if d == old else d for d in deps), _rename_var_expr(body, old, new))
        case abt.MapExpr(binder, body, over):
            new_body = body if binder == old else _rename_var_expr(body, old, new)
            return abt.MapExpr(binder, new_body, _rename_var_expr(over, old, new))
        case abt.LoopExpr(init, max_iters, binder, until, body):
            new_until = until if binder == old else _rename_var_pred(until, old, new)
            new_body = body if binder == old else _rename_var_expr(body, old, new)
            return abt.LoopExpr(_rename_var_expr(init, old, new), max_iters, binder, new_until, new_body)
        case _:
            children, rebuild = _expr_children(expr)
            return rebuild(tuple(_rename_var_expr(c, old, new) for c in children))


def _has_uncaught_call(expr: abt.Expr, codes: frozenset[int]) -> bool:
    match expr:
        case abt.CallExpr():
            return True
        case abt.TolerateExpr(inner_codes, inner_body):
            return False if codes <= inner_codes else _has_uncaught_call(inner_body, codes)
        case _:
            children, _ = _expr_children(expr)
            return any(_has_uncaught_call(c, codes) for c in children)


def audit_tolerate_workflow(
    wf: abt.Workflow,
    codes: frozenset[int],
    target: str,
    origin: object | None,
    out: list[diagnostics.Diagnostic],
    mk_diag: Callable[[str, diagnostics.Code, str, str, object | None], diagnostics.Diagnostic],
) -> None:
    """Reject constructs inside a tolerated sub-workflow that cannot lower via Option-monad short-circuiting."""

    def walk(expr: abt.Expr, span: object | None) -> None:
        match expr:
            case abt.CallExpr(abt.OpaqueTask(), args):
                out.append(
                    mk_diag(
                        target,
                        diagnostics.Code.E303,
                        f"{target} target cannot tolerate a sub-workflow containing an OpaqueTask",
                        "Replace the opaque task with a portable task or move tolerate to individual steps.",
                        span,
                    )
                )
                for _, ae in args:
                    walk(ae, span)
            case abt.CallExpr(abt.Workflow() as sub, args):
                for _, ae in args:
                    walk(ae, span)
                audit_tolerate_workflow(sub, codes, target, span, out, mk_diag)
            case abt.TolerateExpr(inner_codes, _):
                if not (codes <= inner_codes):
                    out.append(
                        mk_diag(
                            target,
                            diagnostics.Code.E303,
                            f"{target} target requires inner tolerate inside a tolerated sub-workflow to cover outer codes",
                            "Use matching/superset exit codes on the inner tolerate, or omit inner tolerate.",
                            span,
                        )
                    )
            case abt.MapExpr(_, body, over):
                walk(over, span)
                if _has_uncaught_call(body, codes):
                    out.append(
                        mk_diag(
                            target,
                            diagnostics.Code.E303,
                            f"{target} target cannot tolerate a sub-workflow containing an un-tolerated scatter (`each:`)",
                            "Put `each:` outside the tolerated sub-workflow, or add `tolerate` to the scattered step.",
                            span,
                        )
                    )
            case _:
                children, _ = _expr_children(expr)
                for c in children:
                    walk(c, span)

    for b in wf.bindings:
        walk(b.expr, b.meta.origin or origin)
    for _, oe in wf.outputs:
        walk(oe, origin)


def _contains_tolerate_wf(wf: abt.Workflow) -> bool:
    def walk(expr: abt.Expr) -> bool:
        match expr:
            case abt.TolerateExpr(_, abt.CallExpr(abt.Workflow(), _)):
                return True
            case abt.CallExpr(abt.Workflow() as sub, args):
                return _contains_tolerate_wf(sub) or any(walk(v) for _, v in args)
            case _:
                children, _ = _expr_children(expr)
                return any(walk(c) for c in children)

    return any(walk(b.expr) for b in wf.bindings) or any(walk(oe) for _, oe in wf.outputs)


class _Fresh:
    """Collision-free variable name allocator within one transformed workflow."""

    __slots__ = ("_n", "_used")

    def __init__(self, used: set[str]) -> None:
        self._used = used
        self._n = 0

    def next(self, prefix: str) -> str:
        cand = f"{prefix}{self._n}"
        self._n += 1
        while cand in self._used:
            cand = f"{prefix}{self._n}"
            self._n += 1
        self._used.add(cand)
        return cand


def _wrap_opt_deps(
    expr: abt.Expr,
    expr_t: types.Type,
    expr_is_opt: bool,
    deps: Sequence[str],
    fresh: _Fresh,
) -> tuple[abt.Expr, bool]:
    if not deps:
        return expr, expr_is_opt
    out_t = types.opt_t(expr_t)
    cur = expr if expr_is_opt else abt.InjExpr("Some", expr, out_t)
    for dep in reversed(deps):
        u = fresh.next("_tu")
        cur = abt.CaseExpr(
            abt.Var(dep),
            (
                abt.CaseArm("Some", u, _rename_var_expr(cur, dep, u)),
                abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), out_t)),
            ),
        )
    return cur, True


def _seq_opt(
    parts: Sequence[tuple[abt.Expr, bool]],
    result_t: types.Type,
    build: Callable[[tuple[abt.Expr, ...]], tuple[abt.Expr, bool]],
    fresh: _Fresh,
) -> tuple[abt.Expr, bool]:
    """Sequence sub-expressions that may be `Opt`-wrapped, short-circuiting on the first `Null`."""
    if not any(is_opt for _, is_opt in parts):
        return build(tuple(e for e, _ in parts))
    out_t = types.opt_t(result_t)

    def go(idx: int, acc: list[abt.Expr]) -> abt.Expr:
        if idx == len(parts):
            built, built_opt = build(tuple(acc))
            return built if built_opt else abt.InjExpr("Some", built, out_t)
        expr, is_opt = parts[idx]
        if not is_opt:
            acc.append(expr)
            return go(idx + 1, acc)
        u = fresh.next("_tb")
        acc.append(abt.Var(u))
        return abt.CaseExpr(
            expr,
            (
                abt.CaseArm("Some", u, go(idx + 1, acc)),
                abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), out_t)),
            ),
        )

    return go(0, []), True


def _tolerate_expr(
    expr: abt.Expr,
    env: Mapping[str, types.Type],
    codes: frozenset[int],
    fresh: _Fresh,
    code_tag: Callable[[frozenset[int]], str],
) -> tuple[abt.Expr, bool]:
    expr_t, errs = statics.check_expr(env, expr)
    assert expr_t is not None and not errs, errs

    def rec(sub: abt.Expr, sub_env: Mapping[str, types.Type] = env) -> tuple[abt.Expr, bool]:
        return _tolerate_expr(sub, sub_env, codes, fresh, code_tag)

    match expr:
        case abt.CallExpr(abt.Workflow() as sub_wf, args):
            names = tuple(k for k, _ in args)
            parts = [rec(v) for _, v in args]
            tol_sub = _tolerate_workflow(sub_wf, codes, code_tag)

            def _build_wf(vs: tuple[abt.Expr, ...]) -> tuple[abt.Expr, bool]:
                return abt.FieldExpr(abt.CallExpr(tol_sub, tuple(zip(names, vs))), "_tol"), True

            return _seq_opt(parts, expr_t, _build_wf, fresh)
        case abt.CallExpr(task, args):
            names = tuple(k for k, _ in args)
            parts = [rec(v) for _, v in args]

            def _build_task(vs: tuple[abt.Expr, ...]) -> tuple[abt.Expr, bool]:
                return abt.TolerateExpr(codes, abt.CallExpr(task, tuple(zip(names, vs)))), True

            return _seq_opt(parts, expr_t, _build_task, fresh)
        case abt.TolerateExpr():
            return _lower_expr_plain(expr, code_tag), False
        case abt.GuardExpr(pred, body):
            new_body, body_opt = rec(body)
            if not body_opt:
                return abt.GuardExpr(pred, new_body), False
            assert isinstance(expr_t, types.SumT)
            out_t = types.opt_t(expr_t)
            g = fresh.next("_tg")
            v = fresh.next("_tv")
            some_val = abt.InjExpr("Some", abt.InjExpr("Some", abt.Var(v), expr_t), out_t)
            null_val = abt.InjExpr("Some", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), expr_t), out_t)
            inner_case = abt.CaseExpr(
                abt.Var(g),
                (abt.CaseArm("Some", v, some_val), abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), out_t))),
            )
            return abt.CaseExpr(
                abt.GuardExpr(pred, new_body),
                (abt.CaseArm("Some", g, inner_case), abt.CaseArm("Null", "_", null_val)),
            ), True
        case abt.CaseExpr(scrut, arms):
            st, _ = statics.check_expr(env, scrut)
            assert isinstance(st, types.SumT)
            s_part = rec(scrut)
            arm_res = [rec(arm.body, {**env, arm.binder: st.arms[arm.label]}) for arm in arms]
            any_opt = any(opt for _, opt in arm_res)
            out_t = types.opt_t(expr_t)
            new_arms = tuple(
                abt.CaseArm(arm.label, arm.binder, ae if (not any_opt or opt) else abt.InjExpr("Some", ae, out_t))
                for arm, (ae, opt) in zip(arms, arm_res)
            )
            return _seq_opt((s_part,), expr_t, lambda vs: (abt.CaseExpr(vs[0], new_arms), any_opt), fresh)
        case abt.ChooseExpr(branches, default):
            br_res = [rec(br.body) for br in branches]
            def_e, def_opt = rec(default)
            any_opt = def_opt or any(opt for _, opt in br_res)
            out_t = types.opt_t(expr_t)
            new_brs = tuple(
                abt.ChooseBranch(br.pred, be if (not any_opt or opt) else abt.InjExpr("Some", be, out_t))
                for br, (be, opt) in zip(branches, br_res)
            )
            new_def = def_e if (not any_opt or def_opt) else abt.InjExpr("Some", def_e, out_t)
            return abt.ChooseExpr(new_brs, new_def), any_opt
        case abt.AfterExpr(deps, body):
            new_body, body_opt = rec(body)
            return abt.AfterExpr(deps, new_body), body_opt
        case abt.MapExpr(binder, body, over):
            over_part = rec(over)
            plain_body = _lower_expr_plain(body, code_tag)
            return _seq_opt((over_part,), expr_t, lambda vs: (abt.MapExpr(binder, plain_body, vs[0]), False), fresh)
        case abt.LoopExpr():
            return expr, False
        case _:
            children, rebuild = _expr_children(expr)
            if not children:
                return expr, False
            return _seq_opt([rec(c) for c in children], expr_t, lambda cs: (rebuild(cs), False), fresh)


def _tolerate_workflow(
    wf: abt.Workflow,
    codes: frozenset[int],
    code_tag: Callable[[frozenset[int]], str],
) -> abt.Workflow:
    wf = _lower_wf(wf, code_tag)
    checked = statics.check_workflow(wf)
    assert checked.ok, checked.errors

    used: set[str] = {p.name for p in wf.inputs} | {b.var for b in wf.bindings}
    fresh = _Fresh(used)
    orig_env: dict[str, types.Type] = {p.name: p.typ for p in wf.inputs}
    opt_vars: list[str] = []
    new_bindings: list[abt.Binding] = []

    for b in wf.bindings:
        bt, berrs = statics.check_expr(orig_env, b.expr)
        assert bt is not None and not berrs, berrs
        body_e, body_opt = _tolerate_expr(b.expr, orig_env, codes, fresh, code_tag)
        free = abt.free_vars_expr(body_e)
        deps = [v for v in opt_vars if v in free]
        final_e, final_opt = _wrap_opt_deps(body_e, bt, body_opt, deps, fresh)
        new_bindings.append(abt.Binding(b.var, final_e, b.meta))
        orig_env[b.var] = bt
        if final_opt:
            opt_vars.append(b.var)

    out_rec_t = types.RecordT(dict(checked.output_types))
    out_names = tuple(k for k, _ in wf.outputs)
    out_parts = [_tolerate_expr(oe, orig_env, codes, fresh, code_tag) for _, oe in wf.outputs]
    rec_e, rec_opt = _seq_opt(
        out_parts, out_rec_t, lambda vs: (abt.RecordExpr(tuple(zip(out_names, vs))), False), fresh
    )
    final_out_e, final_out_opt = _wrap_opt_deps(rec_e, out_rec_t, rec_opt, opt_vars, fresh)
    if not final_out_opt:
        final_out_e = abt.InjExpr("Some", final_out_e, types.opt_t(out_rec_t))
    out_var = fresh.next("_tol_out")
    new_bindings.append(abt.Binding(out_var, final_out_e, abt.StepMeta(out_var)))
    return abt.Workflow(
        name=f"{wf.name}_{code_tag(codes)}",
        inputs=wf.inputs,
        bindings=tuple(new_bindings),
        outputs=(("_tol", abt.Var(out_var)),),
        title=wf.title,
    )


def _lower_expr_plain(expr: abt.Expr, code_tag: Callable[[frozenset[int]], str]) -> abt.Expr:
    match expr:
        case abt.TolerateExpr(codes, abt.CallExpr(abt.Workflow() as sub, args)):
            new_args = tuple((k, _lower_expr_plain(v, code_tag)) for k, v in args)
            return abt.FieldExpr(abt.CallExpr(_tolerate_workflow(sub, codes, code_tag), new_args), "_tol")
        case abt.CallExpr(abt.Workflow() as sub, args):
            new_args = tuple((k, _lower_expr_plain(v, code_tag)) for k, v in args)
            return abt.CallExpr(_lower_wf(sub, code_tag), new_args)
        case _:
            children, rebuild = _expr_children(expr)
            return rebuild(tuple(_lower_expr_plain(c, code_tag) for c in children)) if children else expr


def _lower_wf(wf: abt.Workflow, code_tag: Callable[[frozenset[int]], str]) -> abt.Workflow:
    if not _contains_tolerate_wf(wf):
        return wf
    new_bindings = tuple(abt.Binding(b.var, _lower_expr_plain(b.expr, code_tag), b.meta) for b in wf.bindings)
    new_outputs = tuple((k, _lower_expr_plain(oe, code_tag)) for k, oe in wf.outputs)
    return abt.Workflow(wf.name, wf.inputs, new_bindings, new_outputs, wf.title)


def lower_tolerate_workflows(
    wf: abt.Workflow,
    code_tag: Callable[[frozenset[int]], str],
) -> abt.Workflow:
    """Eliminate `TolerateExpr` on sub-`Workflow` calls via an Option-monad short-circuiting rewrite."""
    return _lower_wf(wf, code_tag)
