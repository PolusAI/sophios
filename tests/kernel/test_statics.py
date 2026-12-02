"""Pillars 1 & 3: Layer-0 purity/diagnostics contracts and property-driven statics sharpness."""
from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
import sys
from hypothesis import assume, given, strategies as st
import pytest

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from .gen import FAST, st_type

REPO_ROOT = Path(__file__).resolve().parents[2]
KERNEL_DIR = REPO_ROOT / "src" / "sophios" / "kernel"
DIAGNOSTICS_FILE = REPO_ROOT / "src" / "sophios" / "diagnostics.py"
FORBIDDEN_IO = frozenset(("os", "subprocess", "tempfile", "pathlib", "shutil", "socket", "urllib", "http"))


def _top_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    names: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=aliases):
                names.update(a.name.split(".")[0] for a in aliases)
            case ast.ImportFrom(level=0, module=mod) if mod:
                names.add(mod.split(".")[0])
    return names


@st.composite
def _st_file_t(draw: st.DrawFn) -> types.FileT:
    segs = draw(st.lists(st.sampled_from(("image", "tif", "tiff", "ome", "bio", "bam")), min_size=0, max_size=3))
    fmt = "/".join(segs) if segs else None
    enc: types.Encoding | None = draw(st.sampled_from((None, "gzip", "bgzip", "zstd")))
    comps = draw(st.frozensets(st.sampled_from((".bai", ".csi", ".tbi")), max_size=3))
    return types.FileT(fmt, enc, comps)


@st.composite
def _st_illegal_adt(draw: st.DrawFn) -> Callable[[], object]:
    """Generate arbitrary illegal ADT/type constructor calls that must fail at construction."""
    kind = draw(st.sampled_from(("dir_both", "empty_sum", "bool_int", "bad_float", "blank_ep", "dup_dir")))
    match kind:
        case "dir_both":
            return lambda: types.DirT(fmt="bio/fastqs", of=draw(st_type(0)))
        case "empty_sum":
            return lambda: types.SumT(())
        case "bool_int":
            b = draw(st.booleans())
            return lambda: abt.IntVal(b)
        case "bad_float":
            bad: object = draw(st.sampled_from((float("nan"), float("inf"), float("-inf"), True, False)))
            return lambda: abt.FloatVal(bad)  # type: ignore[arg-type]
        case "blank_ep":
            ws = draw(st.text(alphabet=" \t\n", max_size=4))
            return lambda: abt.Entrypoint(container=ws)
        case _:
            dup = draw(st.text(alphabet="ab/", min_size=1, max_size=4))
            return lambda: abt.DirVal("/d", ((dup, None), (dup, "h1")))


@st.composite
def _st_bad_task(draw: st.DrawFn) -> tuple[abt.ExecTask, type]:
    """Generate ill-formed ExecTask bodies paired with the exact StaticError class they must trigger."""
    kinds = ("hole_miss", "opt_miss", "opt_type", "rep_type", "stdout_type", "text_type", "glob_type")
    kind = draw(st.sampled_from(kinds))
    p_int = abt.PortDecl("n", types.INT)
    match kind:
        case "hole_miss":
            cmd = abt.Command(abt.HoleWord(abt.PortRef("ghost")))
            return abt.ExecTask("t", (), (), cmd), statics.UnboundName
        case "opt_miss":
            cmd = abt.Command(abt.LitWord("t"), (abt.OptFlagWord("ghost", ()),))
            return abt.ExecTask("t", (), (), cmd), statics.UnboundName
        case "opt_type":
            cmd = abt.Command(abt.LitWord("t"), (abt.OptFlagWord("n", ()),))
            return abt.ExecTask("t", (p_int,), (), cmd), statics.TypeMismatch
        case "rep_type":
            cmd = abt.Command(abt.LitWord("t"), (abt.RepeatWord("n", ()),))
            return abt.ExecTask("t", (p_int,), (), cmd), statics.TypeMismatch
        case "stdout_type":
            bad_t = draw(st_type(0).filter(lambda t: not isinstance(t, types.FileT)))
            out = abt.OutputDecl("o", bad_t, abt.StdoutCapture())
            return abt.ExecTask("t", (), (out,), abt.Command(abt.LitWord("t"))), statics.TypeMismatch
        case "text_type":
            bad_t = draw(st_type(0).filter(lambda t: t != types.STRING))
            out = abt.OutputDecl("o", bad_t, abt.TextOfCapture(abt.StdoutCapture()))
            return abt.ExecTask("t", (), (out,), abt.Command(abt.LitWord("t"))), statics.TypeMismatch
        case _:
            bad_t = draw(st_type(0).filter(lambda t: not isinstance(t, (types.FileT, types.DirT))))
            out = abt.OutputDecl("o", bad_t, abt.GlobCapture(("*.txt",)))
            return abt.ExecTask("t", (), (out,), abt.Command(abt.LitWord("t"))), statics.TypeMismatch


@st.composite
def _st_ill_typed_expr(draw: st.DrawFn) -> tuple[dict[str, types.Type], abt.Expr, type]:
    """Generate ill-typed expressions paired with the exact StaticError class they must trigger."""
    expr_kinds = (
        "var", "after", "empty_map", "mixed_list", "widen", "tolerate", "group_by", "loop", "guard", "task",
    )
    kind = draw(st.sampled_from(expr_kinds))
    match kind:
        case "var":
            name = draw(st.text(alphabet="xyz", min_size=1, max_size=4))
            return {}, abt.Var(name), statics.UnboundName
        case "after":
            name = draw(st.text(alphabet="xyz", min_size=1, max_size=4))
            return {}, abt.AfterExpr((name,), abt.Lit(abt.IntVal(1))), statics.UnboundName
        case "empty_map":
            return {}, abt.Lit(abt.MapVal(())), statics.TypeMismatch
        case "mixed_list":
            pair = (abt.FileVal("/a", "a", fmt="image/tiff"), abt.FileVal("/b", "b", fmt="image/tiff/ome"))
            ordered = pair if draw(st.booleans()) else (pair[1], pair[0])
            return {}, abt.Lit(abt.ListVal(ordered)), statics.TypeMismatch
        case "widen":
            f1 = draw(_st_file_t())
            f2 = draw(_st_file_t())
            assume(not types.refines(f1, f2))
            return {"f": f1}, abt.WidenExpr(abt.Var("f"), f2), statics.TypeMismatch
        case "tolerate":
            bad_codes = draw(
                st.one_of(st.just(frozenset()), st.frozensets(st.integers(0, 5), min_size=1).map(lambda s: s | {0}))
            )
            return {}, abt.TolerateExpr(bad_codes, abt.Lit(abt.IntVal(1))), statics.TypeMismatch
        case "group_by":
            bad_kt = draw(st_type(0).filter(lambda t: t not in (types.INT, types.STRING)))
            env: dict[str, types.Type] = {"xs": types.ListT(types.RecordT({"k": bad_kt}))}
            return env, abt.GroupByExpr(abt.Var("xs"), "k"), statics.TypeMismatch
        case "loop":
            bad_n = draw(st.integers(-5, 0))
            loop = abt.LoopExpr(abt.Lit(abt.IntVal(0)), bad_n, "s", abt.PLit(abt.BoolVal(True)), abt.Var("s"))
            return {}, loop, statics.TypeMismatch
        case "task":
            bad_task, err_cls = draw(_st_bad_task())
            args = tuple((p.name, abt.Lit(abt.IntVal(1))) for p in bad_task.inputs)
            return {}, abt.CallExpr(bad_task, args), err_cls
        case _:
            non_bool = draw(st_type(0).filter(lambda t: t != types.BOOL))
            return {"x": non_bool}, abt.GuardExpr(abt.PVar("x"), abt.Var("x")), statics.BadPredicate


@st.composite
def _st_ill_typed_pred(draw: st.DrawFn) -> tuple[dict[str, types.Type], abt.Pred]:
    """Generate ill-typed predicates covering invalid ==, invalid <, and mixed-type arithmetic."""
    kind = draw(st.sampled_from(("bad_eq", "bad_lt", "mixed_arith")))
    match kind:
        case "bad_eq":
            non_eq = draw(st_type(1).filter(lambda t: not types.is_scalar(t) and not types.is_enum(t)))
            return {"a": non_eq, "b": non_eq}, abt.PCmp("==", abt.PVar("a"), abt.PVar("b"))
        case "bad_lt":
            non_ord = draw(st_type(1).filter(lambda t: t not in (types.INT, types.FLOAT, types.STRING)))
            return {"a": non_ord, "b": non_ord}, abt.PCmp("<", abt.PVar("a"), abt.PVar("b"))
        case _:
            ops: tuple[abt.ArithOp, ...] = ("+", "-", "*", "/", "%")
            op = draw(st.sampled_from(ops))
            t1 = draw(st_type(0))
            t2 = draw(st_type(0))
            assume(not (t1 == t2 and t1 in (types.INT, types.FLOAT)))
            return {"a": t1, "b": t2}, abt.PArith(op, abt.PVar("a"), abt.PVar("b"))


# ---------------------------------------------------------------------------
# Pillar 1: Layer-0 purity & diagnostics contract
# ---------------------------------------------------------------------------


@pytest.mark.fast
def test_layer0_purity_and_diagnostics_contract() -> None:
    """kernel/ (4 pure-stdlib files) and diagnostics.py have zero I/O or Sophios imports."""
    assert sorted(p.name for p in KERNEL_DIR.glob("*.py")) == [
        "__init__.py", "abt.py", "dynamics.py", "statics.py", "types.py",
    ]
    checked_files = [*KERNEL_DIR.glob("*.py"), DIAGNOSTICS_FILE]
    bad = [
        p.name
        for p in checked_files
        if not (
            (imps := _top_imports(p)) <= sys.stdlib_module_names
            and imps.isdisjoint(FORBIDDEN_IO)
            and "sophios" not in imps
        )
    ]
    assert bad == []


@pytest.mark.fast
def test_diagnostics_codes_and_error_fix_contract() -> None:
    """All 23 codes derive exact stage DiagnosticKind, and ERROR requires a non-empty fix."""
    stage = {
        "1": diagnostics.DiagnosticKind.SYNTAX,
        "2": diagnostics.DiagnosticKind.STATIC,
        "3": diagnostics.DiagnosticKind.TARGET,
        "4": diagnostics.DiagnosticKind.PREFLIGHT,
        "5": diagnostics.DiagnosticKind.RUN,
    }
    assert len(diagnostics.Code) == 23 and set(diagnostics.CODE_SLUGS) == set(diagnostics.Code)
    assert all(
        diagnostics.Diagnostic(diagnostics.Severity.ERROR, c, "m", fix="f").kind is stage[c[1]]
        for c in diagnostics.Code
    )
    with pytest.raises(ValueError):
        diagnostics.Diagnostic(diagnostics.Severity.ERROR, diagnostics.Code.E203, "m", fix="   ")


# ---------------------------------------------------------------------------
# Pillar 3: Property-driven statics sharpness
# ---------------------------------------------------------------------------


@pytest.mark.fast
@FAST
@given(f1=_st_file_t(), f2=_st_file_t())
def test_refines_matches_structural_oracle(f1: types.FileT, f2: types.FileT) -> None:
    """refines() matches exact segment-prefix/enc/companions rules and lifts covariantly into DirT(of)."""
    s1 = f1.fmt.split("/") if f1.fmt is not None else None
    s2 = f2.fmt.split("/") if f2.fmt is not None else None
    fmt_ok = s2 is None or (s1 is not None and s1[:len(s2)] == s2)
    expected = fmt_ok and (f2.enc is None or f1.enc == f2.enc) and f2.companions <= f1.companions
    assert types.refines(f1, f1) and types.refines(f1, f2) is expected
    assert types.refines(types.DirT(of=f1), types.DirT(of=f2)) is expected


@pytest.mark.fast
@FAST
@given(
    arms=st.dictionaries(st.sampled_from(("A", "B", "C", "D")), st_type(0), min_size=2, max_size=4),
    drop_idx=st.integers(0, 3),
    add_extra=st.booleans(),
)
def test_case_exhaustiveness_sharpness(arms: dict[str, types.Type], drop_idx: int, add_extra: bool) -> None:
    """Dropping or adding any Sum arm yields exact NonExhaustive(missing, extra)."""
    labels = sorted(arms)
    dropped = labels[drop_idx % len(labels)]
    kept = [abt.CaseArm(lbl, "u", abt.Lit(abt.IntVal(1))) for lbl in labels if lbl != dropped]
    extra: frozenset[str] = frozenset({"Bogus"}) if add_extra else frozenset()
    if add_extra:
        kept.append(abt.CaseArm("Bogus", "u", abt.Lit(abt.IntVal(1))))
    _, errs = statics.check_expr({"s": types.SumT(arms)}, abt.CaseExpr(abt.Var("s"), tuple(kept)))
    assert [e for e in errs if isinstance(e, statics.NonExhaustive)] == [
        statics.NonExhaustive(frozenset({dropped}), extra)
    ]


@pytest.mark.fast
@FAST
@given(
    port_types=st.dictionaries(st.sampled_from(("p0", "p1", "p2")), st_type(0), min_size=1, max_size=3),
    wrong_t=st_type(0),
)
def test_call_arity_and_strict_equality(port_types: dict[str, types.Type], wrong_t: types.Type) -> None:
    """T-Call rejects omitted inputs with MissingInput and mismatched types with TypeMismatch."""
    task = abt.ExecTask(
        "t",
        tuple(abt.PortDecl(k, t) for k, t in port_types.items()),
        (abt.OutputDecl("o", types.INT),),
        abt.Command(abt.LitWord("t")),
    )
    first = next(iter(port_types))
    partial_args = tuple((k, abt.Var(k)) for k in port_types if k != first)
    _, miss = statics.check_expr(port_types, abt.CallExpr(task, partial_args))
    assert any(isinstance(e, statics.MissingInput) and e.port == first for e in miss)

    assume(wrong_t != port_types[first])
    all_args = tuple((k, abt.Var(k)) for k in port_types)
    _, bad = statics.check_expr(port_types | {first: wrong_t}, abt.CallExpr(task, all_args))
    assert any(isinstance(e, statics.TypeMismatch) for e in bad)


@pytest.mark.fast
@FAST
@given(factory=_st_illegal_adt())
def test_adt_constructor_guards(factory: Callable[[], object]) -> None:
    """Illegal local AST/type states are unrepresentable at construction time."""
    with pytest.raises((ValueError, TypeError)):
        factory()


@pytest.mark.fast
@FAST
@given(case=_st_ill_typed_expr())
def test_ill_typed_exprs_rejected(case: tuple[dict[str, types.Type], abt.Expr, type]) -> None:
    """Arbitrary ill-typed expression violations trigger their exact StaticError class."""
    env, expr, expected_err = case
    _, errs = statics.check_expr(env, expr)
    assert any(isinstance(e, expected_err) for e in errs)


@pytest.mark.fast
@FAST
@given(case=_st_ill_typed_pred())
def test_ill_typed_preds_rejected(case: tuple[dict[str, types.Type], abt.Pred]) -> None:
    """Arbitrary ill-typed predicate operators fail with BadPredicate."""
    env, pred = case
    _, errs = statics.check_pred(env, pred)
    assert any(isinstance(e, statics.BadPredicate) for e in errs)


@pytest.mark.fast
@FAST
@given(labels=st.lists(st.text(alphabet="ABCDEF", min_size=1, max_size=4), min_size=2, max_size=4, unique=True))
def test_duplicate_names_and_enum_equality(labels: list[str]) -> None:
    """Duplicate workflow binder/step_id fire DuplicateName; arbitrary Enum == Enum is Bool."""
    wf = abt.Workflow(
        "w",
        (abt.PortDecl("x", types.INT),),
        (
            abt.Binding("a", abt.Lit(abt.IntVal(1)), abt.StepMeta("s1")),
            abt.Binding("a", abt.Lit(abt.IntVal(2)), abt.StepMeta("s1")),
        ),
        (("o", abt.Var("a")),),
    )
    assert {e.kind for e in statics.check_workflow(wf).errors if isinstance(e, statics.DuplicateName)} == {
        "binder", "step_id",
    }
    mode = types.enum_t(*labels)
    eq_pred = abt.PCmp("==", abt.PVar("m1"), abt.PVar("m2"))
    assert statics.check_pred({"m1": mode, "m2": mode}, eq_pred) == (types.BOOL, ())


@pytest.mark.fast
def test_error_isolation_duplicates_and_subworkflow_memo() -> None:
    """Failed let binders don't cascade UnboundName, duplicate outputs still report, and subworkflows check once."""
    task = abt.ExecTask(
        "t", (abt.PortDecl("p", types.INT),), (abt.OutputDecl("o", types.INT),), abt.Command(abt.LitWord("t"))
    )
    wf_cascade = abt.Workflow(
        "c",
        (abt.PortDecl("s", types.STRING),),
        (
            abt.Binding("a", abt.CallExpr(task, (("p", abt.Var("s")),)), abt.StepMeta("s1")),
            abt.Binding("b", abt.FieldExpr(abt.Var("a"), "o"), abt.StepMeta("s2")),
        ),
        (("out", abt.Var("b")), ("out", abt.Lit(abt.IntVal(1)))),
    )
    assert [type(e) for e in statics.check_workflow(wf_cascade).errors] == [statics.TypeMismatch, statics.DuplicateName]

    bad_sub = abt.Workflow("sub", (), (abt.Binding("x", abt.Var("ghost"), abt.StepMeta("s0")),), ())
    wf_calls = abt.Workflow(
        "top",
        (),
        (
            abt.Binding("c1", abt.CallExpr(bad_sub, ()), abt.StepMeta("s1")),
            abt.Binding("c2", abt.CallExpr(bad_sub, ()), abt.StepMeta("s2")),
        ),
        (),
    )
    assert statics.check_workflow(wf_calls).errors == (statics.UnboundName("ghost"),)

    list_opt_t = types.ListT(types.opt_t(types.INT))
    lit_opt = abt.Lit(abt.ListVal((abt.InjVal("Some", abt.IntVal(1)),)), list_opt_t)
    assert statics.check_expr({}, lit_opt) == (list_opt_t, ())
