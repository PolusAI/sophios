"""100% pure big-step sovereign reference oracle for the Sophios Kernel.

Pure Python standard library: zero I/O, zero subprocess, zero tempfile, zero os.
Parameterized solely by an abstract TaskExecutor protocol. Back doors conform
strictly one-way to this oracle up to Observable Equivalence (`observable_equiv`).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import itertools
import math
from typing import Protocol, TypeAlias, TypeVar, assert_never

from . import abt

_T = TypeVar("_T")

MAX_TEXT_OF_BYTES = 65536


@dataclass(frozen=True, slots=True)
class TaskFailed:
    """Task exited with non-zero exit code (including timeout/OOM kills)."""

    step_id: str
    exit_code: int


@dataclass(frozen=True, slots=True)
class CaptureFailed:
    """Task exited 0 but output capture failed (missing, ambiguous, >64 KiB, or non-UTF-8)."""

    step_id: str
    output_name: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class EvalError:
    """Pure Kernel evaluation error (div-by-zero, OOB, KEY_NOT_FOUND, math domain, unbox)."""

    reason: str


RuntimeFailure: TypeAlias = TaskFailed | CaptureFailed | EvalError


@dataclass(frozen=True, slots=True)
class Ok:
    """Successful evaluation result holding a canonical Kernel value."""

    value: abt.Val


@dataclass(frozen=True, slots=True)
class Fail:
    """Failed evaluation result holding one of the 3 closed RuntimeFailure variants."""

    error: RuntimeFailure


EvalResult: TypeAlias = Ok | Fail


class TaskExecutor(Protocol):
    """Abstract leaf-task executor injected into the pure reference oracle."""

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> EvalResult:
        """Execute a leaf task with canonical arguments and return RecordVal outputs or Fail."""
        ...


def sort_glob_paths(paths: Sequence[str]) -> tuple[str, ...]:
    """Sort matched relative POSIX paths in locale-independent Unicode code-point order."""
    return tuple(sorted(paths))


def validate_text_capture(raw: bytes, step_id: str, output_name: str) -> EvalResult:
    """Validate TextOf capture (<= 64 KiB and valid UTF-8), else Fail(CaptureFailed)."""
    if len(raw) > MAX_TEXT_OF_BYTES:
        return Fail(CaptureFailed(step_id, output_name, "TEXT_OVER_64KIB"))
    try:
        return Ok(abt.StringVal(raw.decode("utf-8")))
    except UnicodeDecodeError:
        return Fail(CaptureFailed(step_id, output_name, "INVALID_UTF8"))


def observable_equiv(v1: abt.Val, v2: abt.Val) -> bool:
    """Return True iff v1 and v2 are observably equivalent (ignoring host staging paths)."""
    match (v1, v2):
        case (
            (abt.BoolVal(a), abt.BoolVal(b))
            | (abt.IntVal(a), abt.IntVal(b))
            | (abt.FloatVal(a), abt.FloatVal(b))
            | (abt.StringVal(a), abt.StringVal(b))
        ):
            return a == b
        case (
            abt.FileVal(basename=b1, sha256=s1, companions=c1),
            abt.FileVal(basename=b2, sha256=s2, companions=c2),
        ):
            return b1 == b2 and s1 == s2 and len(c1) == len(c2) and all(
                k1 == k2 and observable_equiv(x, y) for (k1, x), (k2, y) in zip(c1, c2)
            )
        case (abt.DirVal(entries=e1), abt.DirVal(entries=e2)):
            return e1 == e2
        case (abt.ListVal(a), abt.ListVal(b)):
            return len(a) == len(b) and all(observable_equiv(x, y) for x, y in zip(a, b))
        case (abt.MapVal(a), abt.MapVal(b)) | (abt.RecordVal(a), abt.RecordVal(b)):
            return len(a) == len(b) and all(k1 == k2 and observable_equiv(x, y) for (k1, x), (k2, y) in zip(a, b))
        case (abt.InjVal(l1, p1), abt.InjVal(l2, p2)):
            return l1 == l2 and observable_equiv(p1, p2)
        case (abt.DynVal(p1), abt.DynVal(p2)):
            return observable_equiv(p1, p2)
        case _:
            return False


def _child_id(prefix: str, step_id: str) -> str:
    return f"{prefix}/{step_id}" if prefix else step_id


def evaluate_workflow(
    wf: abt.Workflow, inputs: Mapping[str, abt.Val], executor: TaskExecutor, prefix: str = ""
) -> EvalResult:
    """Evaluate a closed Workflow eagerly over its let-telescope."""
    env: dict[str, abt.Val] = {}
    for inp in wf.inputs:
        if inp.name not in inputs:
            return Fail(EvalError(f"MISSING_INPUT:{inp.name}"))
        env[inp.name] = inputs[inp.name]

    for binding in wf.bindings:
        sid = _child_id(prefix, binding.meta.step_id)
        match evaluate_expr(env, binding.expr, executor, sid):
            case Fail() as fail:
                return fail
            case Ok(val):
                env[binding.var] = val

    out_fields: list[tuple[str, abt.Val]] = []
    for name, out_expr in wf.outputs:
        sid = _child_id(prefix, f"{wf.name}.{name}")
        match evaluate_expr(env, out_expr, executor, sid):
            case Fail() as fail:
                return fail
            case Ok(val):
                out_fields.append((name, val))
    return Ok(abt.RecordVal(tuple(out_fields)))


def _finite_float(val: float) -> EvalResult:
    return Ok(abt.FloatVal(val)) if math.isfinite(val) else Fail(EvalError("NON_FINITE_FLOAT"))


def evaluate_pred(env: Mapping[str, abt.Val], pred: abt.Pred) -> EvalResult:
    """Evaluate a pure, terminating predicate with exact cross-target operator semantics."""
    match pred:
        case abt.PLit(value):
            return Ok(value)
        case abt.PVar(name):
            return Ok(val) if (val := env.get(name)) is not None else Fail(EvalError(f"UNBOUND_VAR:{name}"))
        case abt.PField(target, field):
            match evaluate_pred(env, target):
                case Fail() as fail:
                    return fail
                case Ok(abt.RecordVal() as rec) if field in rec.fields:
                    return Ok(rec.fields[field])
                case Ok(abt.RecordVal()):
                    return Fail(EvalError(f"UNKNOWN_FIELD:{field}"))
                case _:
                    return Fail(EvalError("FIELD_ON_NON_RECORD"))
        case abt.PIndex(target, index):
            match (evaluate_pred(env, target), evaluate_pred(env, index)):
                case (Fail() as fail, _) | (_, Fail() as fail):
                    return fail
                case (Ok(abt.ListVal(items)), Ok(abt.IntVal(i))):
                    return Ok(items[i]) if 0 <= i < len(items) else Fail(EvalError("INDEX_OUT_OF_BOUNDS"))
                case (Ok(abt.MapVal() as mp), Ok(abt.StringVal(k))):
                    return Ok(v) if (v := mp.entries.get(k)) is not None else Fail(EvalError("KEY_NOT_FOUND"))
                case _:
                    return Fail(EvalError("INVALID_INDEX"))
        case abt.PIsTag(target, label):
            match evaluate_pred(env, target):
                case Fail() as fail:
                    return fail
                case Ok(abt.InjVal(lbl)):
                    return Ok(abt.BoolVal(lbl == label))
                case _:
                    return Fail(EvalError("IS_TAG_ON_NON_SUM"))
        case abt.PNot(operand):
            match evaluate_pred(env, operand):
                case Fail() as fail:
                    return fail
                case Ok(abt.BoolVal(b)):
                    return Ok(abt.BoolVal(not b))
                case _:
                    return Fail(EvalError("NOT_ON_NON_BOOL"))
        case abt.PAnd(left, right):
            match evaluate_pred(env, left):
                case Fail() as fail:
                    return fail
                case Ok(abt.BoolVal(False)):
                    return Ok(abt.BoolVal(False))
                case Ok(abt.BoolVal(True)):
                    return evaluate_pred(env, right)
                case _:
                    return Fail(EvalError("AND_ON_NON_BOOL"))
        case abt.POr(left, right):
            match evaluate_pred(env, left):
                case Fail() as fail:
                    return fail
                case Ok(abt.BoolVal(True)):
                    return Ok(abt.BoolVal(True))
                case Ok(abt.BoolVal(False)):
                    return evaluate_pred(env, right)
                case _:
                    return Fail(EvalError("OR_ON_NON_BOOL"))
        case abt.PCmp(op, left, right):
            match (evaluate_pred(env, left), evaluate_pred(env, right)):
                case (Fail() as fail, _) | (_, Fail() as fail):
                    return fail
                case (Ok(lv), Ok(rv)) if op == "==":
                    return Ok(abt.BoolVal(lv == rv))
                case (Ok(lv), Ok(rv)) if op == "!=":
                    return Ok(abt.BoolVal(lv != rv))
                case (Ok(abt.IntVal(ia)), Ok(abt.IntVal(ib))):
                    return Ok(abt.BoolVal(_ordered_cmp(op, ia, ib)))
                case (Ok(abt.FloatVal(fa)), Ok(abt.FloatVal(fb))):
                    return Ok(abt.BoolVal(_ordered_cmp(op, fa, fb)))
                case (Ok(abt.StringVal(sa)), Ok(abt.StringVal(sb))):
                    return Ok(abt.BoolVal(_ordered_cmp(op, sa, sb)))
                case _:
                    return Fail(EvalError("INVALID_COMPARISON"))
        case abt.PArith(op, left, right):
            match (evaluate_pred(env, left), evaluate_pred(env, right)):
                case (Fail() as fail, _) | (_, Fail() as fail):
                    return fail
                case (Ok(abt.IntVal(ia)), Ok(abt.IntVal(ib))):
                    return _int_arith(op, ia, ib)
                case (Ok(abt.FloatVal(fa)), Ok(abt.FloatVal(fb))):
                    return _float_arith(op, fa, fb)
                case _:
                    return Fail(EvalError("INVALID_ARITH"))
        case abt.PMath(fn, args):
            vals = _eval_all(args, lambda arg: evaluate_pred(env, arg))
            return vals if isinstance(vals, Fail) else _eval_math(fn, vals)
        case _:
            assert_never(pred)


def _ordered_cmp(op: str, a: int | float | str, b: int | float | str) -> bool:
    match op:
        case "<":
            return a < b  # type: ignore[operator]
        case "<=":
            return a <= b  # type: ignore[operator]
        case ">":
            return a > b  # type: ignore[operator]
        case _:
            return a >= b  # type: ignore[operator]


def _int_arith(op: str, a: int, b: int) -> EvalResult:
    match op:
        case "+":
            return Ok(abt.IntVal(a + b))
        case "-":
            return Ok(abt.IntVal(a - b))
        case "*":
            return Ok(abt.IntVal(a * b))
        case "/":
            if b == 0:
                return Fail(EvalError("DIV_BY_ZERO"))
            try:
                return _finite_float(float(a) / float(b))
            except OverflowError:
                return Fail(EvalError("NON_FINITE_FLOAT"))
        case "%":
            return Fail(EvalError("MOD_BY_ZERO")) if b == 0 else Ok(abt.IntVal(a % b))
        case _:
            return Fail(EvalError("INVALID_ARITH"))


def _float_arith(op: str, a: float, b: float) -> EvalResult:
    match op:
        case "+":
            return _finite_float(a + b)
        case "-":
            return _finite_float(a - b)
        case "*":
            return _finite_float(a * b)
        case "/":
            return Fail(EvalError("DIV_BY_ZERO")) if b == 0.0 else _finite_float(a / b)
        case "%":
            if b == 0.0:
                return Fail(EvalError("MOD_BY_ZERO"))
            q = a / b
            if not math.isfinite(q):
                return Fail(EvalError("NON_FINITE_FLOAT"))
            return _finite_float(a - math.floor(q) * b)
        case _:
            return Fail(EvalError("INVALID_ARITH"))


def _eval_math(fn: str, vals: list[abt.Val]) -> EvalResult:
    match (fn, vals):
        case ("abs", [abt.IntVal(a)]):
            return Ok(abt.IntVal(abs(a)))
        case ("abs", [abt.FloatVal(a)]):
            return _finite_float(abs(a))
        case ("min", [abt.IntVal(a), abt.IntVal(b)]):
            return Ok(abt.IntVal(min(a, b)))
        case ("max", [abt.IntVal(a), abt.IntVal(b)]):
            return Ok(abt.IntVal(max(a, b)))
        case ("min", [abt.FloatVal(a), abt.FloatVal(b)]):
            return _finite_float(min(a, b))
        case ("max", [abt.FloatVal(a), abt.FloatVal(b)]):
            return _finite_float(max(a, b))
        case ("floor", [abt.FloatVal(a)]):
            return Ok(abt.IntVal(math.floor(a)))
        case ("ceil", [abt.FloatVal(a)]):
            return Ok(abt.IntVal(math.ceil(a)))
        case ("round", [abt.FloatVal(a)]):
            return Ok(abt.IntVal(round(a)))
        case ("sqrt", [abt.FloatVal(a)]):
            return Fail(EvalError("MATH_DOMAIN")) if a < 0.0 else _finite_float(math.sqrt(a))
        case ("pow", [abt.FloatVal(a), abt.FloatVal(b)]):
            try:
                return _finite_float(math.pow(a, b))
            except (ValueError, OverflowError):
                return Fail(EvalError("MATH_DOMAIN"))
        case _:
            return Fail(EvalError("INVALID_MATH"))


def _eval_all(items: Iterable[_T], fn: Callable[[_T], EvalResult]) -> list[abt.Val] | Fail:
    vals: list[abt.Val] = []
    for item in items:
        match fn(item):
            case Fail() as fail:
                return fail
            case Ok(val):
                vals.append(val)
    return vals


def _eval_named(
    pairs: Sequence[tuple[str, abt.Expr]],
    env: Mapping[str, abt.Val],
    executor: TaskExecutor,
    step_id: str,
) -> list[tuple[str, abt.Val]] | Fail:
    vals = _eval_all(pairs, lambda pair: evaluate_expr(env, pair[1], executor, step_id))
    return vals if isinstance(vals, Fail) else [(name, val) for (name, _), val in zip(pairs, vals)]


def _eval_list_exprs(
    env: Mapping[str, abt.Val], exprs: Sequence[abt.Expr], executor: TaskExecutor, step_id: str, err_tag: str
) -> list[tuple[abt.Val, ...]] | Fail:
    vals = _eval_all(exprs, lambda e: evaluate_expr(env, e, executor, step_id))
    if isinstance(vals, Fail):
        return vals
    out: list[tuple[abt.Val, ...]] = []
    for val in vals:
        if not isinstance(val, abt.ListVal):
            return Fail(EvalError(err_tag))
        out.append(val.items)
    return out


def evaluate_expr(
    env: Mapping[str, abt.Val], expr: abt.Expr, executor: TaskExecutor, step_id: str = "<expr>"
) -> EvalResult:
    """Evaluate a single Kernel ABT expression under lexical value environment env."""
    match expr:
        case abt.Var(name):
            return Ok(v) if (v := env.get(name)) is not None else Fail(EvalError(f"UNBOUND_VAR:{name}"))
        case abt.Lit(val):
            return Ok(val)
        case abt.RecordExpr(field_exprs):
            fields = _eval_named(field_exprs, env, executor, step_id)
            return fields if isinstance(fields, Fail) else Ok(abt.RecordVal(tuple(fields)))
        case abt.FieldExpr(target, field):
            match evaluate_expr(env, target, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.RecordVal() as rec) if field in rec.fields:
                    return Ok(rec.fields[field])
                case Ok(abt.RecordVal()):
                    return Fail(EvalError(f"UNKNOWN_FIELD:{field}"))
                case _:
                    return Fail(EvalError("FIELD_ON_NON_RECORD"))
        case abt.ListExpr(item_exprs):
            items = _eval_all(item_exprs, lambda e: evaluate_expr(env, e, executor, step_id))
            return items if isinstance(items, Fail) else Ok(abt.ListVal(tuple(items)))
        case abt.InjExpr(label, payload):
            match evaluate_expr(env, payload, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(v):
                    return Ok(abt.InjVal(label, v))
        case abt.WidenExpr(inner):
            return evaluate_expr(env, inner, executor, step_id)
        case abt.BoxExpr(inner):
            match evaluate_expr(env, inner, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(v):
                    return Ok(abt.DynVal(v))
        case abt.UnboxExpr(inner, to_type):
            match evaluate_expr(env, inner, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.DynVal(boxed_val)) if abt.val_has_type(boxed_val, to_type):
                    return Ok(boxed_val)
                case _:
                    return Fail(EvalError("TYPE_MISMATCH"))
        case abt.CallExpr(target, args):
            eval_pairs = _eval_named(args, env, executor, step_id)
            if isinstance(eval_pairs, Fail):
                return eval_pairs
            eval_args = dict(eval_pairs)
            if isinstance(target, abt.Workflow):
                return evaluate_workflow(target, eval_args, executor, prefix=step_id)
            return executor.execute(step_id, target, eval_args)
        case abt.CaseExpr(scrutinee, arms):
            match evaluate_expr(env, scrutinee, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.InjVal(label, inj_val)):
                    for arm in arms:
                        if arm.label == label:
                            return evaluate_expr({**env, arm.binder: inj_val}, arm.body, executor, step_id)
                    return Fail(EvalError(f"NO_CASE_ARM:{label}"))
                case _:
                    return Fail(EvalError("CASE_ON_NON_SUM"))
        case abt.GuardExpr(pred, body):
            match evaluate_pred(env, pred):
                case Fail() as fail:
                    return fail
                case Ok(abt.BoolVal(False)):
                    return Ok(abt.InjVal("Null", abt.UNIT_VAL))
                case Ok(abt.BoolVal(True)):
                    match evaluate_expr(env, body, executor, step_id):
                        case Fail() as fail:
                            return fail
                        case Ok(v):
                            return Ok(abt.InjVal("Some", v))
                case _:
                    return Fail(EvalError("GUARD_NON_BOOL"))
        case abt.ChooseExpr(branches, default):
            for br in branches:
                match evaluate_pred(env, br.pred):
                    case Fail() as fail:
                        return fail
                    case Ok(abt.BoolVal(True)):
                        return evaluate_expr(env, br.body, executor, step_id)
                    case Ok(abt.BoolVal(False)):
                        continue
                    case _:
                        return Fail(EvalError("CHOOSE_NON_BOOL"))
            return evaluate_expr(env, default, executor, step_id)
        case abt.TolerateExpr(codes, body):
            match evaluate_expr(env, body, executor, step_id):
                case Ok(v):
                    return Ok(abt.InjVal("Some", v))
                case Fail(TaskFailed(exit_code=code)) if code in codes:
                    return Ok(abt.InjVal("Null", abt.UNIT_VAL))
                case Fail() as fail:
                    return fail
        case abt.AfterExpr(deps, body):
            for d in deps:
                if d not in env:
                    return Fail(EvalError(f"UNBOUND_DEP:{d}"))
            return evaluate_expr(env, body, executor, step_id)
        case abt.MapExpr(binder, body, over):
            match evaluate_expr(env, over, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.ListVal(xs)):
                    mapped: list[abt.Val] = []
                    for i, elem in enumerate(xs):
                        match evaluate_expr({**env, binder: elem}, body, executor, f"{step_id}[{i}]"):
                            case Fail() as fail:
                                return fail
                            case Ok(v):
                                mapped.append(v)
                    return Ok(abt.ListVal(tuple(mapped)))
                case _:
                    return Fail(EvalError("MAP_ON_NON_LIST"))
        case abt.ZipExpr(lists):
            seqs = _eval_list_exprs(env, lists, executor, step_id, "ZIP_NON_LIST")
            if isinstance(seqs, Fail):
                return seqs
            if not seqs:
                return Fail(EvalError("ZIP_EMPTY"))
            if any(len(s) != len(seqs[0]) for s in seqs[1:]):
                return Fail(EvalError("LENGTH_MISMATCH"))
            return Ok(abt.ListVal(tuple(
                abt.RecordVal(tuple((f"_{col}", seqs[col][i]) for col in range(len(seqs))))
                for i in range(len(seqs[0]))
            )))
        case abt.ProductExpr(lists):
            seqs = _eval_list_exprs(env, lists, executor, step_id, "PRODUCT_NON_LIST")
            if isinstance(seqs, Fail):
                return seqs
            return Ok(abt.ListVal(tuple(
                abt.RecordVal(tuple((f"_{col}", val) for col, val in enumerate(combo)))
                for combo in itertools.product(*seqs)
            )))
        case abt.FlattenExpr(inner):
            match evaluate_expr(env, inner, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.ListVal(outers)):
                    flat: list[abt.Val] = []
                    for sub in outers:
                        if not isinstance(sub, abt.ListVal):
                            return Fail(EvalError("FLATTEN_INNER_NON_LIST"))
                        flat.extend(sub.items)
                    return Ok(abt.ListVal(tuple(flat)))
                case _:
                    return Fail(EvalError("FLATTEN_NON_LIST"))
        case abt.GroupByExpr(inner, key):
            match evaluate_expr(env, inner, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(abt.ListVal(recs)):
                    groups: dict[abt.Val, list[abt.Val]] = {}
                    for item in recs:
                        if not isinstance(item, abt.RecordVal):
                            return Fail(EvalError("GROUP_BY_NON_RECORD"))
                        if (kval := item.fields.get(key)) is None:
                            return Fail(EvalError(f"MISSING_KEY:{key}"))
                        groups.setdefault(kval, []).append(item)
                    return Ok(abt.ListVal(tuple(
                        abt.RecordVal((("items", abt.ListVal(tuple(b))), ("key", k))) for k, b in groups.items()
                    )))
                case _:
                    return Fail(EvalError("GROUP_BY_NON_LIST"))
        case abt.JoinExpr(left, right, lk, rk):
            match (evaluate_expr(env, left, executor, step_id), evaluate_expr(env, right, executor, step_id)):
                case (Fail() as fail, _) | (_, Fail() as fail):
                    return fail
                case (Ok(abt.ListVal(lrecs)), Ok(abt.ListVal(rrecs))):
                    r_index: dict[abt.Val, list[abt.RecordVal]] = {}
                    for r in rrecs:
                        if not isinstance(r, abt.RecordVal):
                            return Fail(EvalError("JOIN_NON_RECORD"))
                        if (rkey := r.fields.get(rk)) is None:
                            return Fail(EvalError(f"MISSING_KEY:{rk}"))
                        r_index.setdefault(rkey, []).append(r)
                    joined: list[abt.Val] = []
                    for left_item in lrecs:
                        if not isinstance(left_item, abt.RecordVal):
                            return Fail(EvalError("JOIN_NON_RECORD"))
                        if (lkey := left_item.fields.get(lk)) is None:
                            return Fail(EvalError(f"MISSING_KEY:{lk}"))
                        for right_item in r_index.get(lkey, ()):
                            joined.append(abt.RecordVal((("key", lkey), ("left", left_item), ("right", right_item))))
                    return Ok(abt.ListVal(tuple(joined)))
                case _:
                    return Fail(EvalError("JOIN_NON_LIST"))
        case abt.LoopExpr(init, max_iters, binder, until, body):
            match evaluate_expr(env, init, executor, step_id):
                case Fail() as fail:
                    return fail
                case Ok(state):
                    for i in range(max_iters):
                        loop_env = {**env, binder: state}
                        match evaluate_pred(loop_env, until):
                            case Fail() as fail:
                                return fail
                            case Ok(abt.BoolVal(True)):
                                return Ok(state)
                            case Ok(abt.BoolVal(False)):
                                match evaluate_expr(loop_env, body, executor, f"{step_id}#iter{i}"):
                                    case Fail() as fail:
                                        return fail
                                    case Ok(nxt):
                                        state = nxt
                            case _:
                                return Fail(EvalError("LOOP_UNTIL_NON_BOOL"))
                    return Ok(state)
        case _:
            assert_never(expr)
