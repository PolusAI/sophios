"""Pillar 4: Semantic oracle properties (1-3 asserts per test, zero hardcoded literal tables)."""
from __future__ import annotations

from collections.abc import Mapping
import itertools
from hypothesis import assume, given, strategies as st
import pytest

from sophios.kernel import abt, dynamics, types
from .gen import FAST


class _StubExec:
    def __init__(
        self, result: dynamics.EvalResult = dynamics.Ok(abt.RecordVal((("o", abt.IntVal(1)),)))
    ) -> None:
        self.calls: list[str] = []
        self.result = result

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        self.calls.append(task.name)
        return self.result


def _task(name: str) -> abt.ExecTask:
    return abt.ExecTask(name, (), (abt.OutputDecl("o", types.INT),), abt.Command(abt.LitWord(name)))


@st.composite
def _st_pred_eval_error(draw: st.DrawFn) -> tuple[dict[str, abt.Val], abt.Pred, str]:
    """Generate arbitrary partial predicate invocations paired with their exact EvalError reason."""
    kind = draw(st.sampled_from(("div0", "mod0", "map_miss", "list_oob", "neg_sqrt", "int_div_ovf", "float_mod_ovf")))
    match kind:
        case "div0":
            a = draw(st.integers(-100, 100))
            return {}, abt.PArith("/", abt.PLit(abt.IntVal(a)), abt.PLit(abt.IntVal(0))), "DIV_BY_ZERO"
        case "mod0":
            a = draw(st.integers(-100, 100))
            return {}, abt.PArith("%", abt.PLit(abt.IntVal(a)), abt.PLit(abt.IntVal(0))), "MOD_BY_ZERO"
        case "map_miss":
            mp = draw(st.dictionaries(st.text(alphabet="ab", min_size=1, max_size=2), st.integers(0, 9), max_size=3))
            missing = draw(st.text(alphabet="xyz", min_size=1, max_size=3))
            mval = abt.MapVal({k: abt.IntVal(v) for k, v in mp.items()})
            return {"m": mval}, abt.PIndex(abt.PVar("m"), abt.PLit(abt.StringVal(missing))), "KEY_NOT_FOUND"
        case "list_oob":
            xs = draw(st.lists(st.integers(0, 9), max_size=4))
            idx = draw(st.one_of(st.integers(-10, -1), st.integers(len(xs), len(xs) + 10)))
            lval = abt.ListVal(tuple(abt.IntVal(x) for x in xs))
            return {"xs": lval}, abt.PIndex(abt.PVar("xs"), abt.PLit(abt.IntVal(idx))), "INDEX_OUT_OF_BOUNDS"
        case "int_div_ovf":
            exp = draw(st.integers(320, 420))
            denom = draw(st.integers(1, 9))
            return {}, abt.PArith("/", abt.PLit(abt.IntVal(10**exp)), abt.PLit(abt.IntVal(denom))), "NON_FINITE_FLOAT"
        case "float_mod_ovf":
            sign = draw(st.sampled_from((-1.0, 1.0)))
            pred = abt.PArith("%", abt.PLit(abt.FloatVal(sign * 1e308)), abt.PLit(abt.FloatVal(1e-10)))
            return {}, pred, "NON_FINITE_FLOAT"
        case _:
            x = draw(st.floats(-1e6, -1e-6, allow_nan=False, allow_infinity=False))
            return {}, abt.PMath("sqrt", (abt.PLit(abt.FloatVal(x)),)), "MATH_DOMAIN"


@pytest.mark.fast
@FAST
@given(
    a=st.one_of(st.integers(-1000, 1000), st.integers(2**53, 2**62)),
    b=st.integers(-1000, 1000).filter(lambda x: x != 0),
    tie=st.integers(-500, 500),
)
def test_predicate_arith_oracles(a: int, b: int, tie: int) -> None:
    """Floored %, binary64 Int/Int -> Float (including > 2^53), and IEEE-754 ties-to-even round on .5."""
    assert dynamics.evaluate_pred({}, abt.PArith("%", abt.PLit(abt.IntVal(a)), abt.PLit(abt.IntVal(b)))) == dynamics.Ok(
        abt.IntVal(a - (a // b) * b)
    )
    assert dynamics.evaluate_pred({}, abt.PArith("/", abt.PLit(abt.IntVal(a)), abt.PLit(abt.IntVal(b)))) == dynamics.Ok(
        abt.FloatVal(float(a) / float(b))
    )
    assert dynamics.evaluate_pred({}, abt.PMath("round", (abt.PLit(abt.FloatVal(tie + 0.5)),))) == dynamics.Ok(
        abt.IntVal(round(tie + 0.5))
    )


@pytest.mark.fast
@FAST
@given(
    s1=st.text(alphabet="aZ\uE000\U00010000\U0001F600", max_size=6),
    s2=st.text(alphabet="aZ\uE000\U00010000\U0001F600", max_size=6),
)
def test_string_lt_uses_code_point_order(s1: str, s2: str) -> None:
    """String < compares Unicode code-point sequences, including above U+FFFF."""
    expected = [ord(c) for c in s1] < [ord(c) for c in s2]
    assert dynamics.evaluate_pred(
        {}, abt.PCmp("<", abt.PLit(abt.StringVal(s1)), abt.PLit(abt.StringVal(s2)))
    ) == dynamics.Ok(abt.BoolVal(expected))


@pytest.mark.fast
@FAST
@given(case=_st_pred_eval_error())
def test_predicate_eval_errors(case: tuple[dict[str, abt.Val], abt.Pred, str]) -> None:
    """Arbitrary partial predicate operations fail deterministically with exact EvalError."""
    env, pred, reason = case
    assert dynamics.evaluate_pred(env, pred) == dynamics.Fail(dynamics.EvalError(reason))


@pytest.mark.fast
@FAST
@given(
    loc1=st.text(alphabet="abc/", min_size=1, max_size=6),
    loc2=st.text(alphabet="xyz/", min_size=1, max_size=6),
    sha1=st.text(alphabet="0123456789abcdef", min_size=4, max_size=8),
    sha2=st.text(alphabet="0123456789abcdef", min_size=4, max_size=8),
    entries=st.dictionaries(
        st.text(alphabet="ab/", min_size=1, max_size=5),
        st.one_of(st.none(), st.just("h1")),
        max_size=4,
    ),
)
def test_observable_equiv_ignores_host_loc_and_dir_order(
    loc1: str, loc2: str, sha1: str, sha2: str, entries: dict[str, str | None]
) -> None:
    """FileVal equiv ignores loc (sensitive to sha256); DirVal equiv ignores loc and entry order."""
    assume(sha1 != sha2)
    f1 = abt.FileVal(loc1, "x.bam", sha1)
    assert dynamics.observable_equiv(f1, abt.FileVal(loc2, "x.bam", sha1))
    assert not dynamics.observable_equiv(f1, abt.FileVal(loc2, "x.bam", sha2))
    items = list(entries.items())
    assert dynamics.observable_equiv(abt.DirVal(loc1, tuple(items)), abt.DirVal(loc2, tuple(reversed(items))))


@pytest.mark.fast
@FAST
@given(codes=st.frozensets(st.integers(1, 10), min_size=1, max_size=4), exit_code=st.integers(1, 200))
def test_tolerate_failure_boundaries(codes: frozenset[int], exit_code: int) -> None:
    """tolerate catches listed TaskFailed codes, unblocks AfterExpr iff caught, and never swallows capture/eval."""
    ex = _StubExec(dynamics.Fail(dynamics.TaskFailed("s", exit_code)))
    res = dynamics.evaluate_expr({}, abt.TolerateExpr(codes, abt.CallExpr(_task("t"), ())), ex, "s")
    expected: dynamics.EvalResult = (
        dynamics.Ok(abt.InjVal("Null", abt.UNIT_VAL))
        if exit_code in codes
        else dynamics.Fail(dynamics.TaskFailed("s", exit_code))
    )
    assert res == expected

    wf = abt.Workflow(
        "w",
        (),
        (
            abt.Binding("a", abt.TolerateExpr(codes, abt.CallExpr(_task("t"), ())), abt.StepMeta("sa")),
            abt.Binding("b", abt.AfterExpr(("a",), abt.Lit(abt.IntVal(7))), abt.StepMeta("sb")),
        ),
        (("out", abt.Var("b")),),
    )
    assert (dynamics.evaluate_workflow(wf, {}, ex) == dynamics.Ok(abt.RecordVal((("out", abt.IntVal(7)),)))) is (
        exit_code in codes
    )

    cap = dynamics.Fail(dynamics.CaptureFailed("s", "out"))
    assert dynamics.evaluate_expr({}, abt.TolerateExpr(codes, abt.CallExpr(_task("t"), ())), _StubExec(cap), "s") == cap
    bad_unbox = abt.TolerateExpr(codes, abt.UnboxExpr(abt.BoxExpr(abt.Lit(abt.IntVal(1))), types.STRING))
    assert dynamics.evaluate_expr({}, bad_unbox, _StubExec(), "s") == dynamics.Fail(dynamics.EvalError("TYPE_MISMATCH"))


@pytest.mark.fast
@FAST
@given(
    xs=st.lists(st.integers(-10, 10), max_size=4),
    ys=st.lists(st.text(alphabet="ab", min_size=1, max_size=2), max_size=4),
)
def test_zip_and_product_oracles(xs: list[int], ys: list[str]) -> None:
    """zip enforces equal length; product matches lexicographic itertools.product."""
    lx = abt.ListExpr(tuple(abt.Lit(abt.IntVal(x)) for x in xs), types.INT)
    ly = abt.ListExpr(tuple(abt.Lit(abt.StringVal(y)) for y in ys), types.STRING)
    expected_zip: dynamics.EvalResult = (
        dynamics.Fail(dynamics.EvalError("LENGTH_MISMATCH"))
        if len(xs) != len(ys)
        else dynamics.Ok(
            abt.ListVal(
                tuple(abt.RecordVal((("_0", abt.IntVal(x)), ("_1", abt.StringVal(y)))) for x, y in zip(xs, ys))
            )
        )
    )
    assert dynamics.evaluate_expr({}, abt.ZipExpr((lx, ly)), _StubExec()) == expected_zip
    expected_prod = tuple(
        abt.RecordVal((("_0", abt.IntVal(x)), ("_1", abt.StringVal(y)))) for x, y in itertools.product(xs, ys)
    )
    assert dynamics.evaluate_expr({}, abt.ProductExpr((lx, ly)), _StubExec()) == dynamics.Ok(abt.ListVal(expected_prod))


@pytest.mark.fast
@FAST
@given(
    rows_l=st.lists(st.tuples(st.sampled_from(("k1", "k2", "k3")), st.integers(0, 9)), max_size=5),
    rows_r=st.lists(st.tuples(st.sampled_from(("k1", "k2", "k3")), st.integers(0, 9)), max_size=5),
)
def test_group_by_and_join_oracles(rows_l: list[tuple[str, int]], rows_r: list[tuple[str, int]]) -> None:
    """group_by preserves first-seen key order; join preserves left-outer, right-inner order."""
    l_val = abt.ListVal(tuple(abt.RecordVal((("k", abt.StringVal(k)), ("v", abt.IntVal(v)))) for k, v in rows_l))
    r_val = abt.ListVal(tuple(abt.RecordVal((("k", abt.StringVal(k)), ("w", abt.IntVal(w)))) for k, w in rows_r))
    buckets: dict[str, list[abt.RecordVal]] = {}
    for k, v in rows_l:
        buckets.setdefault(k, []).append(abt.RecordVal((("k", abt.StringVal(k)), ("v", abt.IntVal(v)))))
    expected_gb = tuple(
        abt.RecordVal((("items", abt.ListVal(tuple(b))), ("key", abt.StringVal(k)))) for k, b in buckets.items()
    )
    assert dynamics.evaluate_expr({"l": l_val}, abt.GroupByExpr(abt.Var("l"), "k"), _StubExec()) == dynamics.Ok(
        abt.ListVal(expected_gb)
    )

    expected_join = tuple(
        abt.RecordVal((
            ("key", abt.StringVal(kl)),
            ("left", abt.RecordVal((("k", abt.StringVal(kl)), ("v", abt.IntVal(vl))))),
            ("right", abt.RecordVal((("k", abt.StringVal(kr)), ("w", abt.IntVal(wr))))),
        ))
        for kl, vl in rows_l for kr, wr in rows_r if kl == kr
    )
    assert dynamics.evaluate_expr(
        {"l": l_val, "r": r_val}, abt.JoinExpr(abt.Var("l"), abt.Var("r"), "k", "k"), _StubExec()
    ) == dynamics.Ok(abt.ListVal(expected_join))


@pytest.mark.fast
@FAST
@given(
    paths=st.lists(st.text(alphabet="aZ\uE000\U00010000/", min_size=1, max_size=5), max_size=6),
    raw=st.binary(max_size=128),
)
def test_glob_sort_and_text_capture_oracles(paths: list[str], raw: bytes) -> None:
    """sort_glob_paths uses code-point order; validate_text_capture enforces <=64KiB and UTF-8."""
    assert dynamics.sort_glob_paths(paths) == tuple(sorted(paths, key=lambda s: [ord(c) for c in s]))
    try:
        expected: dynamics.EvalResult = dynamics.Ok(abt.StringVal(raw.decode("utf-8")))
    except UnicodeDecodeError:
        expected = dynamics.Fail(dynamics.CaptureFailed("s", "out", "INVALID_UTF8"))
    assert dynamics.validate_text_capture(raw, "s", "out") == expected
    assert isinstance(dynamics.validate_text_capture(b"a" * 65537, "s", "out"), dynamics.Fail)


@pytest.mark.fast
@FAST
@given(xs=st.lists(st.integers(-2, 2), max_size=5), p1=st.booleans(), p2=st.booleans())
def test_control_laziness_and_order(xs: list[int], p1: bool, p2: bool) -> None:
    """choose/guard/case never invoke untaken arms, and map/flatten preserve exact element order."""
    ex = _StubExec()
    skip = abt.FieldExpr(abt.CallExpr(_task("skip"), ()), "o")
    chosen = abt.ChooseExpr(
        (
            abt.ChooseBranch(abt.PLit(abt.BoolVal(p1)), abt.Lit(abt.IntVal(1))),
            abt.ChooseBranch(abt.PLit(abt.BoolVal(p2)), skip if p1 else abt.Lit(abt.IntVal(2))),
        ),
        skip if (p1 or p2) else abt.Lit(abt.IntVal(3)),
    )
    guarded = abt.GuardExpr(abt.PCmp(">", abt.PVar("x"), abt.PLit(abt.IntVal(0))), abt.Var("x"))
    unwrapped = abt.CaseExpr(
        guarded,
        (
            abt.CaseArm("Some", "v", abt.ListExpr((abt.Var("v"), chosen), types.INT)),
            abt.CaseArm("Null", "_", abt.ListExpr((chosen,), types.INT)),
        ),
    )
    assert dynamics.evaluate_expr({}, abt.GuardExpr(abt.PLit(abt.BoolVal(False)), skip), ex) == dynamics.Ok(
        abt.InjVal("Null", abt.UNIT_VAL)
    )
    lazy_case = abt.CaseExpr(
        abt.InjExpr("Some", abt.Lit(abt.IntVal(0)), types.opt_t(types.INT)),
        (abt.CaseArm("Some", "v", abt.Var("v")), abt.CaseArm("Null", "_", skip)),
    )
    assert dynamics.evaluate_expr({}, lazy_case, ex) == dynamics.Ok(abt.IntVal(0))

    over = abt.ListExpr(tuple(abt.Lit(abt.IntVal(x)) for x in xs), types.INT)
    flat = abt.FlattenExpr(abt.MapExpr("x", unwrapped, over))
    pick = 1 if p1 else (2 if p2 else 3)
    expected = tuple(abt.IntVal(v) for x in xs for v in ((x, pick) if x > 0 else (pick,)))
    assert dynamics.evaluate_expr({}, flat, ex) == dynamics.Ok(abt.ListVal(expected))
    assert ex.calls == []


def _subwf_with_call(sub: abt.Workflow, step_id: str, *, mapped: bool = False) -> abt.Workflow:
    if mapped:
        expr: abt.Expr = abt.MapExpr("x", abt.CallExpr(sub, ()), abt.ListExpr((abt.Lit(abt.IntVal(1)),), types.INT))
        return abt.Workflow("top", (), (abt.Binding("m", expr, abt.StepMeta(step_id)),), ())
    call = abt.CallExpr(sub, (("p", abt.Var("x")),))
    return abt.Workflow(
        "m", (abt.PortDecl("x", types.INT),), (abt.Binding("y", call, abt.StepMeta(step_id)),),
        (("v", abt.FieldExpr(abt.Var("y"), "v")),),
    )


@pytest.mark.fast
@FAST
@given(x=st.integers(-50, 50), max_iters=st.integers(1, 6), exit_code=st.integers(1, 200))
def test_subworkflow_inlining_and_failure_path(x: int, max_iters: int, exit_code: int) -> None:
    """Subworkflow matches inlining, LoopExpr respects max_iters, and nested failures preserve outer[i]/inner."""
    sub = abt.Workflow(
        "sub", (abt.PortDecl("p", types.INT),), (abt.Binding("r", abt.Var("p"), abt.StepMeta("s0")),),
        (("v", abt.Var("r")),),
    )
    assert dynamics.evaluate_workflow(_subwf_with_call(sub, "m0"), {"x": abt.IntVal(x)}, _StubExec()) == dynamics.Ok(
        abt.RecordVal((("v", abt.IntVal(x)),))
    )

    loop_ex = _StubExec(dynamics.Ok(abt.RecordVal((("o", abt.IntVal(1)),))))
    loop = abt.LoopExpr(
        abt.Lit(abt.IntVal(0)), max_iters, "s", abt.PLit(abt.BoolVal(False)),
        abt.FieldExpr(abt.CallExpr(_task("step"), ()), "o"),
    )
    assert dynamics.evaluate_expr({}, loop, loop_ex) == dynamics.Ok(abt.IntVal(1)) and len(loop_ex.calls) == max_iters

    class _FailExec:
        def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
            return dynamics.Fail(dynamics.TaskFailed(step_id, exit_code))

    fail_sub = abt.Workflow("sub", (), (abt.Binding("r", abt.CallExpr(_task("t"), ()), abt.StepMeta("s0")),), ())
    assert dynamics.evaluate_workflow(_subwf_with_call(fail_sub, "outer", mapped=True), {}, _FailExec()) == (
        dynamics.Fail(dynamics.TaskFailed("outer[0]/s0", exit_code))
    )
