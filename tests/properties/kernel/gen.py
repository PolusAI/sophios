"""Type-directed (Gamma, tau) -> e Hypothesis synthesizer and generic AST helpers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from typing import Any
from hypothesis import strategies as st

from core.budgets import budget
from sophios.kernel import abt, dynamics, types

FAST = budget(150)

SCALAR_TYPES: tuple[types.Type, ...] = (types.BOOL, types.INT, types.FLOAT, types.STRING)
FORMATS: tuple[str | None, ...] = (None, "bio/fastq", "image/tiff", "image/tiff/ome")
FIELD_NAMES: tuple[str, ...] = ("a", "b", "c")
SUM_LABELS: tuple[str, ...] = ("Alpha", "Beta", "Gamma")


def free_vars(node: object) -> set[str]:
    """Collect all free Var/PVar/AfterExpr.deps names structurally via match/case."""
    match node:
        case abt.Var(name) | abt.PVar(name):
            return {name}
        case abt.AfterExpr(deps, body):
            return set(deps) | free_vars(body)
        case abt.CaseArm(binder=binder, body=body):
            return free_vars(body) - {binder}
        case abt.MapExpr(binder, body, over):
            return free_vars(over) | (free_vars(body) - {binder})
        case abt.LoopExpr(init, _, binder, until, body):
            return free_vars(init) | ((free_vars(until) | free_vars(body)) - {binder})
        case tuple() | list():
            return set().union(*(free_vars(item) for item in node)) if node else set()
        case _ if is_dataclass(node) and not isinstance(node, type):
            return set().union(*(free_vars(getattr(node, f.name)) for f in fields(node))) if fields(node) else set()
        case _:
            return set()


def st_type(max_depth: int = 2) -> st.SearchStrategy[types.Type]:
    """Generate arbitrary closed Kernel types up to max_depth."""
    fmts_st = st.sampled_from(
        (
            frozenset(),
            frozenset({"bio/fastq"}),
            frozenset({"image/tiff"}),
            frozenset({"image/tiff/ome"}),
            frozenset({"bio/fastq", "image/tiff"}),
        )
    )
    leaf: st.SearchStrategy[types.Type] = st.one_of(
        st.sampled_from(SCALAR_TYPES),
        st.builds(types.FileT, fmts=fmts_st),
        st.builds(types.DirT, fmt=st.sampled_from(FORMATS)),
        st.just(types.UNIT),
        st.just(types.enum_t("Fast", "Accurate")),
    )
    if max_depth <= 0:
        return leaf
    child = st_type(max_depth - 1)
    return st.one_of(
        leaf,
        st.builds(types.ListT, elem=child),
        st.builds(types.MapT, value=child),
        st.builds(types.opt_t, elem=child),
        st.dictionaries(st.sampled_from(FIELD_NAMES), child, min_size=1, max_size=3).map(types.RecordT),
        st.dictionaries(st.sampled_from(SUM_LABELS), child, min_size=2, max_size=3).map(types.SumT),
    )


def st_val(typ: types.Type) -> st.SearchStrategy[abt.Val]:
    """Generate canonical Val guaranteed to satisfy val_has_type(val, typ)."""
    match typ:
        case types.BoolT():
            return st.booleans().map(abt.BoolVal)
        case types.IntT():
            return st.integers(-40, 40).map(abt.IntVal)
        case types.FloatT():
            return st.floats(-50.0, 50.0, allow_nan=False, allow_infinity=False).map(abt.FloatVal)
        case types.StringT():
            return st.text(alphabet="abcXYZ01", max_size=5).map(abt.StringVal)
        case types.FileT(fmts, enc, comps):
            picked_fmt = min(fmts) if fmts else None
            return st.text(alphabet="abcdef", min_size=1, max_size=4).map(
                lambda s: abt.FileVal(
                    f"/work/{s}.dat",
                    f"{s}.dat",
                    f"sha_{s}",
                    picked_fmt,
                    enc,
                    tuple(
                        (suf, abt.FileVal(f"/work/{s}.dat{suf}", f"{s}.dat{suf}", f"sha_{s}{suf}"))
                        for suf in sorted(comps)
                    ),
                )
            )
        case types.DirT(fmt):
            return st.text(alphabet="abcdef", min_size=1, max_size=4).map(
                lambda s: abt.DirVal(f"/dir/{s}", ((f"{s}/f.txt", f"sha_{s}"), ("empty", None)), fmt)
            )
        case types.ListT(elem):
            return st.lists(st_val(elem), max_size=3).map(lambda xs: abt.ListVal(tuple(xs)))
        case types.MapT(val_t):
            return st.dictionaries(st.sampled_from(("k1", "k2", "k3")), st_val(val_t), max_size=3).map(abt.MapVal)
        case types.RecordT(()):
            return st.just(abt.UNIT_VAL)
        case types.RecordT(items):
            return st.fixed_dictionaries({name: st_val(ft) for name, ft in items}).map(abt.RecordVal)
        case types.SumT(items):
            def _wrap(lbl: str) -> Callable[[abt.Val], abt.Val]:
                return lambda v: abt.InjVal(lbl, v)

            return st.one_of(*[st_val(pt).map(_wrap(lbl)) for lbl, pt in items])
        case _:
            return st_val(types.INT)


def st_variant(typ: types.Type) -> st.SearchStrategy[types.Type]:
    """Generate a type like `typ` whose File and Dir leaves get a format and companions of their own, and whose
    Records may lose fields."""
    match typ:
        case types.FileT():
            companions = st.sampled_from((frozenset(), frozenset({".bai"})))
            fmts_st = st.sampled_from(tuple(frozenset({f}) if f else frozenset() for f in FORMATS))
            return st.builds(types.FileT, fmts=fmts_st, companions=companions)
        case types.DirT():
            return st.builds(types.DirT, fmt=st.sampled_from(FORMATS))
        case types.ListT(elem):
            return st_variant(elem).map(types.ListT)
        case types.MapT(value):
            return st_variant(value).map(types.MapT)
        case types.RecordT(items) if items:
            names = st.sets(st.sampled_from([name for name, _ in items]), min_size=1)
            return names.flatmap(
                lambda kept: st.fixed_dictionaries({name: st_variant(field) for name, field in items if name in kept})
            ).map(types.RecordT)
        case types.SumT(items):
            return st.fixed_dictionaries({label: st_variant(arm) for label, arm in items}).map(types.SumT)
        case _:
            return st.just(typ)


@st.composite
def st_mixed_members(draw: st.DrawFn) -> abt.Val:
    """Generate a List or Map whose members are alike but may differ at any depth: in a File's format or
    companions, in which arm of a Sum they are, in a Record's fields, or by being empty."""
    base = draw(st_type(max_depth=2))
    members = draw(st.lists(st_variant(base).flatmap(st_val), min_size=1, max_size=3))
    if draw(st.booleans()):
        return abt.MapVal(tuple(zip(("k1", "k2", "k3"), members)))
    return abt.ListVal(tuple(members))


@dataclass(frozen=True)
class MockExecutor:
    """Pure deterministic TaskExecutor returning typed outputs or configured failures."""

    outputs_by_task: Mapping[str, abt.RecordVal]
    fail_tasks: Mapping[str, int]

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        """Return Fail(TaskFailed) if configured, else the task's deterministic RecordVal."""
        if task.name in self.fail_tasks:
            return dynamics.Fail(dynamics.TaskFailed(step_id, self.fail_tasks[task.name]))
        return dynamics.Ok(self.outputs_by_task[task.name])


@st.composite
def st_bool_pred(draw: st.DrawFn, env: Mapping[str, types.Type]) -> abt.Pred:
    """Synthesize a guaranteed Bool-typed predicate exercising all 11 Pred forms."""
    choices: list[abt.Pred] = [
        abt.PLit(abt.BoolVal(draw(st.booleans()))),
        abt.PCmp("<", abt.PLit(abt.IntVal(draw(st.integers(-5, 5)))), abt.PLit(abt.IntVal(3))),
    ]
    for name, typ in env.items():
        match typ:
            case types.BoolT():
                choices.extend([abt.PVar(name), abt.PNot(abt.PVar(name))])
            case types.IntT():
                choices.append(abt.PCmp("<=", abt.PVar(name), abt.PLit(abt.IntVal(draw(st.integers(-10, 10))))))
            case types.ListT():
                choices.append(abt.PCmp(">=", abt.PLen(abt.PVar(name)), abt.PLit(abt.IntVal(0))))
            case types.SumT(items):
                choices.append(abt.PIsTag(abt.PVar(name), draw(st.sampled_from(tuple(lbl for lbl, _ in items)))))
            case types.RecordT(items):
                choices.extend(abt.PField(abt.PVar(name), fn) for fn, ft in items if ft == types.BOOL)
            case types.MapT(types.BoolT()):
                idx_p = abt.PIndex(abt.PVar(name), abt.PLit(abt.StringVal("k1")))
                choices.append(abt.POr(abt.PLit(abt.BoolVal(True)), idx_p))
                choices.append(abt.PHas(abt.PVar(name), abt.PLit(abt.StringVal("k1"))))
                choices.append(abt.PCmp(">=", abt.PLen(abt.PVar(name)), abt.PLit(abt.IntVal(0))))
            case types.MapT():
                choices.append(abt.PHas(abt.PVar(name), abt.PLit(abt.StringVal("k1"))))
                choices.append(abt.PCmp(">=", abt.PLen(abt.PVar(name)), abt.PLit(abt.IntVal(0))))
    first = draw(st.sampled_from(choices))
    return abt.PAnd(first, draw(st.sampled_from(choices))) if len(choices) > 1 and draw(st.booleans()) else first


@st.composite
def st_typed_expr(
    draw: st.DrawFn,
    env: Mapping[str, types.Type],
    target_t: types.Type,
    depth: int,
    counter: list[int],
    tasks: dict[str, tuple[abt.ExecTask, abt.RecordVal]],
    allow_after: bool = True,
) -> abt.Expr:
    """Type-directed (Gamma, tau) -> e synthesis covering all 22 Kernel Expr forms."""
    matching_vars = [name for name, typ in env.items() if typ == target_t]
    if matching_vars and (depth <= 0 or draw(st.integers(0, 3)) == 0):
        return abt.Var(draw(st.sampled_from(matching_vars)))
    if depth <= 0:
        return _leaf_expr(draw, target_t)

    sum_vars = [name for name, typ in env.items() if isinstance(typ, types.SumT)]
    rec_matches = [
        (name, fn)
        for name, typ in env.items()
        if isinstance(typ, types.RecordT)
        for fn, ft in typ.items
        if ft == target_t
    ]
    options = ["lit", "choose", "box_unbox", "call", "loop"]
    if allow_after and env:
        options.append("after")
    if sum_vars:
        options.append("case")
    if rec_matches:
        options.append("field")
    match target_t:
        case types.RecordT(items) if items:
            options.append("record")
        case types.ListT(types.RecordT() as elem):
            options.extend(["list", "map", "flatten"])
            if set(elem.fields) == {"_0", "_1"}:
                options.extend(["zip", "product"])
            if set(elem.fields) == {"key", "items"} and elem.fields["key"] in (types.INT, types.STRING):
                match elem.fields["items"]:
                    case types.ListT(types.RecordT() as inner) if inner.fields.get("k") == elem.fields["key"]:
                        options.append("group_by")
            if set(elem.fields) == {"key", "left", "right"}:
                options.append("join")
        case types.ListT():
            options.extend(["list", "map", "flatten"])
        case types.SumT() as styp:
            options.append("inj")
            if set(styp.arms) == {"Null", "Some"} and styp.arms["Null"] == types.UNIT:
                options.extend(["guard", "tolerate"])
        case types.FileT(fmts, None, comps) if not fmts and not comps:
            options.append("widen")

    choice = draw(st.sampled_from(options))
    match (choice, target_t):
        case ("lit", _):
            return _leaf_expr(draw, target_t)
        case ("field", _):
            vname, fname = draw(st.sampled_from(rec_matches))
            return abt.FieldExpr(abt.Var(vname), fname)
        case ("record", types.RecordT(items)):
            return abt.RecordExpr(
                tuple((fn, draw(st_typed_expr(env, ft, depth - 1, counter, tasks))) for fn, ft in items)
            )
        case ("list", types.ListT(elem_t)):
            n = draw(st.integers(0, 2))
            return abt.ListExpr(
                tuple(draw(st_typed_expr(env, elem_t, depth - 1, counter, tasks)) for _ in range(n)), elem_t
            )
        case ("map", types.ListT(elem_t)):
            elem_choices: tuple[types.Type, ...] = (types.INT, types.STRING, types.BOOL)
            in_t: types.Type = draw(st.sampled_from(elem_choices))
            over = draw(st_typed_expr(env, types.ListT(in_t), depth - 1, counter, tasks))
            binder = _fresh("m", counter)
            return abt.MapExpr(
                binder, draw(st_typed_expr({**env, binder: in_t}, elem_t, depth - 1, counter, tasks)), over
            )
        case ("flatten", types.ListT()):
            return abt.FlattenExpr(draw(st_typed_expr(env, types.ListT(target_t), depth - 1, counter, tasks)))
        case ("zip", types.ListT(types.RecordT() as elem)):
            t0 = elem.fields["_0"]
            t1 = elem.fields["_1"]
            n = draw(st.integers(0, 2))
            return abt.ZipExpr((
                abt.ListExpr(tuple(_leaf_expr(draw, t0) for _ in range(n)), t0),
                abt.ListExpr(tuple(_leaf_expr(draw, t1) for _ in range(n)), t1),
            ))
        case ("product", types.ListT(types.RecordT() as elem)):
            p0 = draw(st_typed_expr(env, types.ListT(elem.fields["_0"]), depth - 1, counter, tasks))
            p1 = draw(st_typed_expr(env, types.ListT(elem.fields["_1"]), depth - 1, counter, tasks))
            return abt.ProductExpr((p0, p1))
        case ("group_by", types.ListT(types.RecordT() as elem)):
            return abt.GroupByExpr(draw(st_typed_expr(env, elem.fields["items"], depth - 1, counter, tasks)), "k")
        case ("join", types.ListT(types.RecordT() as elem)):
            match (elem.fields["left"], elem.fields["right"], elem.fields["key"]):
                case (types.RecordT() as lt, types.RecordT() as rt, kt) if (
                    lt.fields.get("k") == kt and rt.fields.get("k") == kt
                ):
                    le = draw(st_typed_expr(env, types.ListT(lt), depth - 1, counter, tasks))
                    re = draw(st_typed_expr(env, types.ListT(rt), depth - 1, counter, tasks))
                    return abt.JoinExpr(le, re, "k", "k")
                case _:
                    return _leaf_expr(draw, target_t)
        case ("inj", types.SumT(items) as styp):
            lbl, pt = draw(st.sampled_from(items))
            return abt.InjExpr(lbl, draw(st_typed_expr(env, pt, depth - 1, counter, tasks)), styp)
        case ("guard", types.SumT() as styp):
            body = draw(st_typed_expr(env, styp.arms["Some"], depth - 1, counter, tasks))
            return abt.GuardExpr(draw(st_bool_pred(env)), body)
        case ("tolerate", types.SumT() as styp):
            body = draw(st_typed_expr(env, styp.arms["Some"], depth - 1, counter, tasks))
            return abt.TolerateExpr(frozenset({1, 2}), body)
        case ("choose", _):
            br_body = draw(st_typed_expr(env, target_t, depth - 1, counter, tasks))
            br = abt.ChooseBranch(draw(st_bool_pred(env)), br_body)
            return abt.ChooseExpr((br,), draw(st_typed_expr(env, target_t, depth - 1, counter, tasks)))
        case ("case", _):
            sname = draw(st.sampled_from(sum_vars))
            case_sum_t = env[sname]
            assert isinstance(case_sum_t, types.SumT)
            arms = tuple(
                abt.CaseArm(
                    lbl,
                    (b := _fresh("c", counter)),
                    draw(st_typed_expr({**env, b: pt}, target_t, depth - 1, counter, tasks)),
                )
                for lbl, pt in case_sum_t.items
            )
            return abt.CaseExpr(abt.Var(sname), arms)
        case ("widen", _):
            return abt.WidenExpr(
                draw(st_typed_expr(env, types.file_t("image/tiff/ome"), depth - 1, counter, tasks)), types.FileT()
            )
        case ("box_unbox", _):
            return abt.UnboxExpr(
                abt.BoxExpr(draw(st_typed_expr(env, target_t, depth - 1, counter, tasks))), target_t
            )
        case ("loop", _):
            init = draw(st_typed_expr(env, target_t, depth - 1, counter, tasks))
            binder = _fresh("lp", counter)
            loop_env = {**env, binder: target_t}
            until = draw(st_bool_pred(loop_env))
            body = draw(st_typed_expr(loop_env, target_t, depth - 1, counter, tasks))
            return abt.LoopExpr(init, draw(st.integers(1, 3)), binder, until, body)
        case ("after", _):
            dep = draw(st.sampled_from(tuple(env)))
            return abt.AfterExpr(
                (dep,), draw(st_typed_expr(env, target_t, depth - 1, counter, tasks, allow_after=False))
            )
        case _:
            tname = _fresh("task", counter)
            ports: list[abt.PortDecl] = []
            args: list[tuple[str, abt.Expr]] = []
            if env:
                pname = draw(st.sampled_from(tuple(env)))
                ports.append(abt.PortDecl("in0", env[pname]))
                args.append(("in0", abt.Var(pname)))
            task = abt.ExecTask(
                tname, tuple(ports), (abt.OutputDecl("res", target_t),), abt.Command(abt.LitWord(tname))
            )
            tasks[tname] = (task, abt.RecordVal((("res", draw(st_val(target_t))),)))
            return abt.FieldExpr(abt.CallExpr(task, tuple(args)), "res")


def _leaf_expr(draw: st.DrawFn, target_t: types.Type) -> abt.Expr:
    match target_t:
        case types.RecordT(items):
            return abt.RecordExpr(tuple((fn, _leaf_expr(draw, ft)) for fn, ft in items))
        case types.ListT(elem):
            return abt.ListExpr((), elem)
        case types.MapT():
            return abt.Lit(abt.MapVal(()), target_t)
        case types.SumT(items) as styp:
            lbl, pt = draw(st.sampled_from(items))
            return abt.InjExpr(lbl, _leaf_expr(draw, pt), styp)
        case types.FileT(fmts) if len(fmts) > 1:
            return abt.Lit(draw(st_val(target_t)), target_t)
        case _:
            return abt.Lit(draw(st_val(target_t)))


def _fresh(prefix: str, counter: list[int]) -> str:
    counter[0] += 1
    return f"{prefix}_{counter[0]}"


@dataclass(frozen=True)
class GeneratedWorkflow:
    """Well-typed synthesized workflow, matching inputs, executor, and alpha-renamed twin."""

    workflow: abt.Workflow
    alpha_twin: abt.Workflow
    inputs: Mapping[str, abt.Val]
    executor: MockExecutor
    task_names: tuple[str, ...]


@st.composite
def st_typed_workflow(draw: st.DrawFn, min_steps: int = 1, max_steps: int = 5) -> GeneratedWorkflow:
    """Synthesize a well-typed Workflow alongside a guaranteed alpha-equivalent twin."""
    counter = [0]
    tasks: dict[str, tuple[abt.ExecTask, abt.RecordVal]] = {}
    inputs_decl: list[abt.PortDecl] = []
    input_vals: dict[str, abt.Val] = {}
    env: dict[str, types.Type] = {}
    for idx in range(draw(st.integers(1, 2))):
        name = f"in_{idx}"
        typ = draw(st_type(max_depth=1))
        inputs_decl.append(abt.PortDecl(name, typ))
        input_vals[name] = draw(st_val(typ))
        env[name] = typ

    bindings: list[abt.Binding] = []
    twin_bindings: list[abt.Binding] = []
    twin_map: dict[str, str] = {}
    for idx in range(draw(st.integers(min_steps, max_steps))):
        step_t = draw(st_type(max_depth=1))
        expr = draw(st_typed_expr(env, step_t, depth=2, counter=counter, tasks=tasks))
        var_name = f"v_{idx}"
        twin_var = f"w_{idx}"
        meta = abt.StepMeta(f"step_{idx}", frozenset({"cpu"}), f"line:{idx + 1}")
        bindings.append(abt.Binding(var_name, expr, meta))
        twin_bindings.append(abt.Binding(twin_var, _subst_expr(expr, twin_map), meta))
        twin_map[var_name] = twin_var
        env[var_name] = step_t

    wf = abt.Workflow("gen", tuple(inputs_decl), tuple(bindings), (("result", abt.Var(bindings[-1].var)),))
    twin = abt.Workflow("gen", tuple(inputs_decl), tuple(twin_bindings), (("result", abt.Var(twin_bindings[-1].var)),))
    outputs_by_task = {tn: ov for tn, (_, ov) in tasks.items()}
    return GeneratedWorkflow(wf, twin, input_vals, MockExecutor(outputs_by_task, {}), tuple(tasks))


def _subst_pred(pred: abt.Pred, mapping: dict[str, str]) -> abt.Pred:
    match pred:
        case abt.PLit():
            return pred
        case abt.PVar(name):
            return abt.PVar(mapping.get(name, name))
        case abt.PField(target, fld):
            return abt.PField(_subst_pred(target, mapping), fld)
        case abt.PIndex(target, idx):
            return abt.PIndex(_subst_pred(target, mapping), _subst_pred(idx, mapping))
        case abt.PLen(target):
            return abt.PLen(_subst_pred(target, mapping))
        case abt.PHas(target, key):
            return abt.PHas(_subst_pred(target, mapping), _subst_pred(key, mapping))
        case abt.PNot(inner):
            return abt.PNot(_subst_pred(inner, mapping))
        case abt.PAnd(left, right):
            return abt.PAnd(_subst_pred(left, mapping), _subst_pred(right, mapping))
        case abt.POr(left, right):
            return abt.POr(_subst_pred(left, mapping), _subst_pred(right, mapping))
        case abt.PCmp(op, left, right):
            return abt.PCmp(op, _subst_pred(left, mapping), _subst_pred(right, mapping))
        case abt.PIsTag(target, label):
            return abt.PIsTag(_subst_pred(target, mapping), label)


def _subst_expr(node: abt.Expr, mapping: dict[str, str]) -> abt.Expr:
    match node:
        case abt.Lit():
            return node
        case abt.Var(name):
            return abt.Var(mapping.get(name, name))
        case abt.RecordExpr(items):
            return abt.RecordExpr(tuple((k, _subst_expr(v, mapping)) for k, v in items))
        case abt.FieldExpr(target, fld):
            return abt.FieldExpr(_subst_expr(target, mapping), fld)
        case abt.ListExpr(items, elem_t):
            return abt.ListExpr(tuple(_subst_expr(it, mapping) for it in items), elem_t)
        case abt.InjExpr(label, payload, sum_t):
            return abt.InjExpr(label, _subst_expr(payload, mapping), sum_t)
        case abt.WidenExpr(inner, to_t):
            return abt.WidenExpr(_subst_expr(inner, mapping), to_t)
        case abt.BoxExpr(inner):
            return abt.BoxExpr(_subst_expr(inner, mapping))
        case abt.UnboxExpr(inner, to_t):
            return abt.UnboxExpr(_subst_expr(inner, mapping), to_t)
        case abt.CallExpr(target, args):
            return abt.CallExpr(target, tuple((k, _subst_expr(v, mapping)) for k, v in args))
        case abt.CaseExpr(scrut, arms):
            return abt.CaseExpr(
                _subst_expr(scrut, mapping),
                tuple(
                    abt.CaseArm(arm.label, f"{arm.binder}_a", _subst_expr(
                        arm.body, mapping | {arm.binder: f"{arm.binder}_a"}))
                    for arm in arms
                ),
            )
        case abt.GuardExpr(pred, body):
            return abt.GuardExpr(_subst_pred(pred, mapping), _subst_expr(body, mapping))
        case abt.ChooseExpr(branches, default):
            return abt.ChooseExpr(
                tuple(abt.ChooseBranch(_subst_pred(br.pred, mapping), _subst_expr(br.body, mapping)) for br in branches),
                _subst_expr(default, mapping),
            )
        case abt.TolerateExpr(codes, body):
            return abt.TolerateExpr(codes, _subst_expr(body, mapping))
        case abt.AfterExpr(deps, body):
            return abt.AfterExpr(tuple(mapping.get(d, d) for d in deps), _subst_expr(body, mapping))
        case abt.MapExpr(binder, body, over):
            new_b = f"{binder}_a"
            return abt.MapExpr(new_b, _subst_expr(body, mapping | {binder: new_b}), _subst_expr(over, mapping))
        case abt.ZipExpr(lists):
            return abt.ZipExpr(tuple(_subst_expr(it, mapping) for it in lists))
        case abt.ProductExpr(lists):
            return abt.ProductExpr(tuple(_subst_expr(it, mapping) for it in lists))
        case abt.FlattenExpr(inner):
            return abt.FlattenExpr(_subst_expr(inner, mapping))
        case abt.GroupByExpr(inner, key):
            return abt.GroupByExpr(_subst_expr(inner, mapping), key)
        case abt.JoinExpr(left, right, lk, rk):
            return abt.JoinExpr(_subst_expr(left, mapping), _subst_expr(right, mapping), lk, rk)
        case abt.LoopExpr(init, max_iters, binder, until, body):
            new_b = f"{binder}_a"
            sub = mapping | {binder: new_b}
            return abt.LoopExpr(_subst_expr(init, mapping), max_iters, new_b, _subst_pred(until, sub), _subst_expr(body, sub))
