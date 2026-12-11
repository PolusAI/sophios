"""Target-agnostic ABT constructor and RuntimeFailure conformance suites (`door <= dynamics`)."""
from collections.abc import Callable
from pathlib import Path

from sophios import driver
from sophios.driver.frontdoor import CompositeResolver
from sophios.kernel import abt, dynamics, types
from .harness import dir_val, file_val

__all__ = [
    "FAILURE_BUILDERS",
    "POSITIVE_BUILDERS",
    "build_words_and_numerics_wf",
]


def _std_task(name: str, tmp_dir: Path) -> abt.Task:
    obj, diags = CompositeResolver(tmp_dir).resolve(name)
    assert isinstance(obj, (abt.ExecTask, abt.ScriptTask)) and not diags, diags
    return obj


def build_std_and_staging_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """All 6 std tools (including shell-metacharacter `append`, `list_files`, `locate`), `StageText`, `Needs.env`, and 0-output `after:`."""
    t_touch, t_append, t_cat, t_echo, t_list, t_loc = (
        _std_task(n, tmp_dir) for n in ("touch", "append", "cat", "echo", "list_files", "locate")
    )
    sample_dir = tmp_dir / "sample_dir"
    sample_dir.mkdir(exist_ok=True)
    (sample_dir / "a.txt").write_text("alpha", encoding="utf-8")
    (sample_dir / "b.log").write_text("beta", encoding="utf-8")
    noop = abt.ScriptTask(name="noop_side", inputs=(), outputs=(), body="true\n")
    env_stage = abt.ScriptTask(
        name="env_stage",
        inputs=(abt.PortDecl("greeting", types.STRING),),
        outputs=(abt.OutputDecl("note", types.STRING, abt.TextOfCapture(("staged/msg.txt",))),),
        body='printf \'%s:%s\' "${SOPHIOS_TAG:-fallback}" "$(cat staged/in.txt)" > staged/msg.txt\n',
        stage=(abt.StageText(("staged/in.txt",), (abt.PortRef("greeting"),)),),
        needs=abt.Needs(env=(("SOPHIOS_TAG", ("TAG_", abt.PortRef("greeting"))),)),
    )
    wf = abt.Workflow(
        "std_and_stage",
        (abt.PortDecl("fname", types.STRING), abt.PortDecl("line", types.STRING), abt.PortDecl("src_dir", types.DirT())),
        (
            abt.Binding("side", abt.CallExpr(noop, ()), abt.StepMeta("side")),
            abt.Binding("mk", abt.AfterExpr(("side",), abt.CallExpr(
                t_touch, (("filename", abt.Var("fname")),))), abt.StepMeta("mk")),
            abt.Binding(
                "add",
                abt.CallExpr(t_append, (("file", abt.FieldExpr(abt.Var("mk"), "file")), ("str", abt.Var("line")))),
                abt.StepMeta("add"),
            ),
            abt.Binding("rd", abt.CallExpr(t_cat, (("file", abt.FieldExpr(abt.Var("add"), "file")),)), abt.StepMeta("rd")),
            abt.Binding("ec", abt.CallExpr(t_echo, (("message", abt.Lit(abt.StringVal("-n"))),)), abt.StepMeta("ec")),
            abt.Binding("lf_pat", abt.CallExpr(t_list, (("dir", abt.Var("src_dir")),
                        ("pattern", abt.Lit(abt.StringVal("*.txt"))))), abt.StepMeta("lf_pat")),
            abt.Binding("lf_def", abt.CallExpr(t_list, (("dir", abt.Var("src_dir")),
                        ("pattern", abt.Lit(abt.StringVal("*"))))), abt.StepMeta("lf_def")),
            abt.Binding("loc", abt.CallExpr(t_loc, (("dir", abt.Var("src_dir")),
                        ("pattern", abt.Lit(abt.StringVal("*.txt"))))), abt.StepMeta("loc")),
            abt.Binding("st", abt.CallExpr(env_stage, (("greeting", abt.Var("line")),)), abt.StepMeta("st")),
        ),
        (
            ("cat_file", abt.FieldExpr(abt.Var("rd"), "stdout")),
            ("echoed", abt.FieldExpr(abt.Var("ec"), "stdout")),
            ("listed_txt", abt.FieldExpr(abt.Var("lf_pat"), "files")),
            ("listed_all", abt.FieldExpr(abt.Var("lf_def"), "files")),
            ("located", abt.FieldExpr(abt.Var("loc"), "file")),
            ("note", abt.FieldExpr(abt.Var("st"), "note")),
        ),
    )
    return wf, {
        "fname": abt.StringVal("note.txt"),
        "line": abt.StringVal("a; echo INJECTED 'café' two words"),
        "src_dir": dir_val(sample_dir),
    }


def build_words_and_numerics_wf(tmp_dir: Path, big_int: int) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """`FlagWord`, nested `OptWord`/`RepeatWord`, literal `$(...)`, hyphenated port, `Int`, and `Float` (including `1.0`)."""
    sample = tmp_dir / "archive.tar.gz"
    sample.write_text("payload", encoding="utf-8")
    join_part = abt.JoinWord((
        abt.HoleWord(abt.PortRef("f", "nameroot")),
        abt.LitWord(":"),
        abt.HoleWord(abt.PortRef("f", "nameext")),
    ))
    probe = abt.ExecTask(
        name="word_probe",
        inputs=(
            abt.PortDecl("flag_off", types.opt_t(types.BOOL)),
            abt.PortDecl("flag_on", types.opt_t(types.BOOL)),
            abt.PortDecl("files", types.opt_t(types.ListT(types.FileT()))),
            abt.PortDecl("big", types.INT),
            abt.PortDecl("flt", types.FLOAT),
            abt.PortDecl("whole_flt", types.FLOAT),
            abt.PortDecl("my-tag", types.STRING),
        ),
        outputs=(abt.OutputDecl("line", types.STRING, abt.TextOfCapture(abt.StdoutCapture())),),
        cmd=abt.Command(
            abt.LitWord("printf"),
            (
                abt.LitWord("%s|"),
                abt.LitWord("$(inputs)"),
                abt.LitWord(r"\$(inputs)"),
                abt.LitWord('a") + b'),
                abt.FlagWord(abt.PortRef("flag_off"), (abt.LitWord("BAD"),)),
                abt.FlagWord(abt.PortRef("flag_on"), (abt.LitWord("ON"),)),
                abt.OptWord(abt.PortRef("files"), "xs", (abt.RepeatWord(abt.PortRef("xs"), "f", (join_part,)),)),
                abt.HoleWord(abt.PortRef("big")),
                abt.HoleWord(abt.PortRef("flt")),
                abt.HoleWord(abt.PortRef("whole_flt")),
                abt.HoleWord(abt.PortRef("my-tag")),
            ),
        ),
    )
    call = abt.CallExpr(probe, tuple((p.name, abt.Var(p.name)) for p in probe.inputs))
    wf = abt.Workflow(
        "words_wf", probe.inputs, (abt.Binding("p", call, abt.StepMeta("p")),
                                   ), (("out", abt.FieldExpr(abt.Var("p"), "line")),)
    )
    inputs: dict[str, abt.Val] = {
        "flag_off": abt.InjVal("Some", abt.BoolVal(False)),
        "flag_on": abt.InjVal("Some", abt.BoolVal(True)),
        "files": abt.InjVal("Some", abt.ListVal((file_val(sample),))),
        "big": abt.IntVal(big_int),
        "flt": abt.FloatVal(1.5),
        "whole_flt": abt.FloatVal(1.0),
        "my-tag": abt.StringVal("hyphen-ok"),
    }
    return wf, inputs


def build_abt_constructors_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Exercises all portable `Expr` and `Pred` constructors in one workflow."""
    _ = tmp_dir
    delayed = abt.ScriptTask(
        name="delayed",
        inputs=(abt.PortDecl("n", types.INT), abt.PortDecl("bias", types.INT)),
        outputs=(abt.OutputDecl("txt", types.STRING, abt.TextOfCapture(abt.StdoutCapture())),),
        body='if [ "$N" = "1" ]; then sleep 0.15; fi\nprintf \'%s:%s\' "$N" "$BIAS"\n',
        needs=abt.Needs(env=(("N", (abt.PortRef("n"),)), ("BIAS", (abt.PortRef("bias"),)))),
    )
    may_fail = abt.ScriptTask(
        name="may_fail",
        inputs=(abt.PortDecl("rc", types.INT),),
        outputs=(abt.OutputDecl("ok", types.STRING, abt.TextOfCapture(abt.StdoutCapture())),),
        body="printf 'ok'; exit \"$RC\"\n",
        needs=abt.Needs(env=(("RC", (abt.PortRef("rc"),)),)),
    )
    globber = abt.ScriptTask(
        name="globber",
        inputs=(),
        outputs=(abt.OutputDecl("items", types.ListT(types.FileT()), abt.GlobCapture(("*/*.dat",))),),
        body="mkdir x y; printf b > x/b_2.dat; printf B > x/B_1.dat; printf a > y/a_3.dat; printf x > x/.hidden.dat\n",
    )
    mode_t = types.enum_t("Fast", "Full")
    sub_mode_t = types.enum_t("C", "D")
    opt_rec_t = types.opt_t(types.RecordT({"a": types.STRING}))
    row_l = types.RecordT({"k": types.STRING, "v": types.INT})
    row_r = types.RecordT({"rk": types.STRING, "tag": types.STRING})
    pred_choose = abt.PCmp("==", abt.PIndex(abt.PVar("mp"), abt.PLit(abt.StringVal("k1"))), abt.PLit(abt.IntVal(9)))
    left_rows = abt.ListExpr(
        (
            abt.Lit(abt.RecordVal({"k": abt.StringVal("constructor"), "v": abt.IntVal(1)}), row_l),
            abt.Lit(abt.RecordVal({"k": abt.StringVal("b"), "v": abt.IntVal(2)}), row_l),
        ),
        row_l,
    )
    right_rows = abt.ListExpr(
        (abt.Lit(abt.RecordVal({"rk": abt.StringVal("constructor"), "tag": abt.StringVal("hit")}), row_r),), row_r
    )
    nested_case = abt.CaseExpr(
        abt.Var("mode"),
        (
            abt.CaseArm(
                "Fast",
                "_o1",
                abt.CaseExpr(
                    abt.Var("sub_mode"),
                    (abt.CaseArm("C", "_i1", abt.Lit(abt.IntVal(11))), abt.CaseArm("D", "_i2", abt.Lit(abt.IntVal(12)))),
                ),
            ),
            abt.CaseArm(
                "Full",
                "_o2",
                abt.CaseExpr(
                    abt.Var("sub_mode"),
                    (abt.CaseArm("C", "_i3", abt.Lit(abt.IntVal(21))), abt.CaseArm("D", "_i4", abt.Lit(abt.IntVal(22)))),
                ),
            ),
        ),
    )
    untaken_field_case = abt.CaseExpr(
        abt.Var("opt_rec"),
        (
            abt.CaseArm("Some", "rec_x", abt.FieldExpr(abt.Var("rec_x"), "a")),
            abt.CaseArm("Null", "_nu", abt.Lit(abt.StringVal("none"))),
        ),
    )
    guarded_map = abt.GuardExpr(
        abt.PIsTag(abt.PVar("mode"), "Fast"),
        abt.MapExpr("mx", abt.Var("mx"), abt.Var("xs")),
    )
    chosen_map = abt.ChooseExpr(
        (abt.ChooseBranch(abt.PIsTag(abt.PVar("mode"), "Fast"), abt.MapExpr("cx1", abt.Var("cx1"), abt.Var("xs"))),),
        abt.MapExpr("cx2", abt.Var("cx2"), abt.Var("xs")),
    )
    wf = abt.Workflow(
        "abt_all",
        (
            abt.PortDecl("xs", types.ListT(types.INT)),
            abt.PortDecl("empty_xs", types.ListT(types.INT)),
            abt.PortDecl("bias", types.INT),
            abt.PortDecl("mode", mode_t),
            abt.PortDecl("sub_mode", sub_mode_t),
            abt.PortDecl("opt_rec", opt_rec_t),
            abt.PortDecl("mp", types.MapT(types.INT)),
        ),
        (
            abt.Binding(
                "mapped",
                abt.MapExpr(
                    "x", abt.FieldExpr(
                        abt.CallExpr(
                            delayed, (("n", abt.Var("x")), ("bias", abt.Var("bias")))), "txt"), abt.Var("xs")),
                abt.StepMeta("mapped"),
            ),
            abt.Binding(
                "mapped_empty",
                abt.MapExpr(
                    "e", abt.FieldExpr(
                        abt.CallExpr(
                            delayed, (("n", abt.Var("e")), ("bias", abt.Var("bias")))), "txt"), abt.Var("empty_xs")),
                abt.StepMeta("mapped_empty"),
            ),
            abt.Binding(
                "skipped",
                abt.GuardExpr(abt.PIsTag(abt.PVar("mode"), "Fast"), abt.CallExpr(
                    may_fail, (("rc", abt.Lit(abt.IntVal(9))),))),
                abt.StepMeta("skipped"),
            ),
            abt.Binding(
                "tol_null",
                abt.TolerateExpr(frozenset({2}), abt.CallExpr(may_fail, (("rc", abt.Lit(abt.IntVal(2))),))),
                abt.StepMeta("tol_null"),
            ),
            abt.Binding(
                "tol_some",
                abt.AfterExpr(
                    ("tol_null",), abt.TolerateExpr(
                        frozenset(
                            {2}), abt.CallExpr(
                            may_fail, (("rc", abt.Lit(
                                abt.IntVal(0))),)))),
                abt.StepMeta("tol_some"),
            ),
            abt.Binding("matched", nested_case, abt.StepMeta("matched")),
            abt.Binding("untaken_fld", untaken_field_case, abt.StepMeta("untaken_fld")),
            abt.Binding("guarded_map", guarded_map, abt.StepMeta("guarded_map")),
            abt.Binding("chosen_map", chosen_map, abt.StepMeta("chosen_map")),
            abt.Binding(
                "chosen",
                abt.ChooseExpr(
                    (abt.ChooseBranch(
                        pred_choose, abt.Lit(
                            abt.StringVal("yes"))),), abt.Lit(
                        abt.StringVal("no"))),
                abt.StepMeta("chosen"),
            ),
            abt.Binding("unboxed", abt.UnboxExpr(abt.BoxExpr(abt.Var("matched")), types.INT), abt.StepMeta("unboxed")),
            abt.Binding("zipped", abt.ZipExpr((abt.Var("xs"), abt.Var("mapped"))), abt.StepMeta("zipped")),
            abt.Binding(
                "prod",
                abt.ProductExpr((abt.ListExpr((abt.Lit(abt.IntVal(1)),), types.INT), abt.Var("xs"))),
                abt.StepMeta("prod"),
            ),
            abt.Binding(
                "flat",
                abt.FlattenExpr(abt.ListExpr((abt.Var("xs"), abt.Var("empty_xs")), types.ListT(types.INT))),
                abt.StepMeta("flat"),
            ),
            abt.Binding(
                "joined",
                abt.GroupByExpr(
                    abt.JoinExpr(
                        left_rows,
                        right_rows,
                        "k",
                        "rk"),
                    "key"),
                abt.StepMeta("joined")),
            abt.Binding("globs", abt.FieldExpr(abt.CallExpr(globber, ()), "items"), abt.StepMeta("globs")),
        ),
        (
            ("mapped", abt.Var("mapped")),
            ("mapped_empty", abt.Var("mapped_empty")),
            ("skipped", abt.Var("skipped")),
            ("tol_null", abt.Var("tol_null")),
            ("tol_some", abt.Var("tol_some")),
            ("untaken_fld", abt.Var("untaken_fld")),
            ("guarded_map", abt.Var("guarded_map")),
            ("chosen_map", abt.Var("chosen_map")),
            ("chosen", abt.Var("chosen")),
            ("unboxed", abt.Var("unboxed")),
            ("zipped", abt.Var("zipped")),
            ("prod", abt.Var("prod")),
            ("flat", abt.Var("flat")),
            ("joined", abt.Var("joined")),
            ("globs", abt.Var("globs")),
        ),
    )
    inputs: dict[str, abt.Val] = {
        "xs": abt.ListVal((abt.IntVal(1), abt.IntVal(2), abt.IntVal(3))),
        "empty_xs": abt.ListVal(()),
        "bias": abt.IntVal(10),
        "mode": abt.InjVal("Full", abt.UNIT_VAL),
        "sub_mode": abt.InjVal("D", abt.UNIT_VAL),
        "opt_rec": abt.InjVal("Null", abt.UNIT_VAL),
        "mp": abt.MapVal({"k1": abt.IntVal(9)}),
    }
    return wf, inputs


_FORMS = Path(__file__).resolve().parents[1] / "surface" / "fixtures" / "forms"


def build_loops_wf(_tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """A tool in nested loops and in lockstep loops, and the outputs each loop's items give."""
    wf = driver.load(_FORMS / "each_items.wic", search_dirs=(_FORMS,)).kernel
    assert isinstance(wf, abt.Workflow)
    ns = abt.ListVal((abt.IntVal(1), abt.IntVal(2)))
    ss = abt.ListVal((abt.StringVal("a"), abt.StringVal("b")))
    return wf, {"ns": ns, "ss": ss}


POSITIVE_BUILDERS: tuple[tuple[str, Callable[[Path], tuple[abt.Workflow, dict[str, abt.Val]]]], ...] = (
    ("std_and_staging", build_std_and_staging_wf),
    ("words_and_numerics", lambda p: build_words_and_numerics_wf(p, (1 << 50) + 3)),
    ("abt_constructors", build_abt_constructors_wf),
    ("loops", build_loops_wf),
)


def _fail_untolerated_exit() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "fail_rc", (), (abt.OutputDecl(
            "o", types.STRING, abt.TextOfCapture(
                abt.StdoutCapture())),), "exit 2\n")
    wf = abt.Workflow(
        "f_rc", (), (abt.Binding(
            "s", abt.TolerateExpr(
                frozenset(
                    {1}), abt.CallExpr(
                    t, ())), abt.StepMeta("s")),), (("r", abt.Var("s")),)
    )
    return wf, {}


def _fail_ambiguous_opt_glob() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "ambig_glob", (), (abt.OutputDecl("f", types.opt_t(types.FileT()), abt.GlobCapture(("*.out",))),),
        "printf '1' > a.out; printf '2' > b.out\n",
    )
    wf = abt.Workflow(
        "f_glob", (), (abt.Binding(
            "s", abt.CallExpr(
                t, ()), abt.StepMeta("s")),), (("r", abt.FieldExpr(
                    abt.Var("s"), "f")),))
    return wf, {}


def _fail_over_64kib_text() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "big_txt", (), (abt.OutputDecl("txt", types.STRING, abt.TextOfCapture(("big.txt",))),),
        "dd if=/dev/zero bs=1024 count=68 2>/dev/null | tr '\\0' 'a' > big.txt\n",
    )
    wf = abt.Workflow(
        "f_64k", (), (abt.Binding(
            "s", abt.CallExpr(
                t, ()), abt.StepMeta("s")),), (("r", abt.FieldExpr(
                    abt.Var("s"), "txt")),))
    return wf, {}


def _fail_unbox_mismatch() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    wf = abt.Workflow(
        "f_unbox", (), (abt.Binding("s", abt.UnboxExpr(abt.BoxExpr(abt.Lit(abt.IntVal(7))), types.STRING), abt.StepMeta("s")),),
        (("r", abt.Var("s")),),
    )
    return wf, {}


def _fail_zip_length_mismatch() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    wf = abt.Workflow(
        "f_zip",
        (abt.PortDecl("a", types.ListT(types.INT)), abt.PortDecl("b", types.ListT(types.INT))),
        (abt.Binding("z", abt.ZipExpr((abt.Var("a"), abt.Var("b"))), abt.StepMeta("z")),),
        (("r", abt.Var("z")),),
    )
    return wf, {"a": abt.ListVal((abt.IntVal(1), abt.IntVal(2))), "b": abt.ListVal((abt.IntVal(1),))}


def _fail_pred_index_oob() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    pred = abt.PCmp("==", abt.PIndex(abt.PVar("xs"), abt.PLit(abt.IntVal(5))), abt.PLit(abt.IntVal(1)))
    wf = abt.Workflow(
        "f_oob",
        (abt.PortDecl("xs", types.ListT(types.INT)),),
        (abt.Binding("g", abt.GuardExpr(pred, abt.Lit(abt.IntVal(1))), abt.StepMeta("g")),),
        (("r", abt.Var("g")),),
    )
    return wf, {"xs": abt.ListVal((abt.IntVal(1),))}


FAILURE_BUILDERS: tuple[
    tuple[str, Callable[[], tuple[abt.Workflow, dict[str, abt.Val]]], type[dynamics.RuntimeFailure]], ...
] = (
    ("task_failed_untolerated", _fail_untolerated_exit, dynamics.TaskFailed),
    ("capture_failed_ambiguous_glob", _fail_ambiguous_opt_glob, dynamics.CaptureFailed),
    ("capture_failed_over_64kib", _fail_over_64kib_text, dynamics.CaptureFailed),
    ("eval_error_unbox_mismatch", _fail_unbox_mismatch, dynamics.EvalError),
    ("eval_error_zip_mismatch", _fail_zip_length_mismatch, dynamics.EvalError),
    ("eval_error_pred_index_oob", _fail_pred_index_oob, dynamics.EvalError),
)
