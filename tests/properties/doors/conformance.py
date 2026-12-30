"""Target-agnostic ABT constructor, generated runnable workflow, and RuntimeFailure conformance suites (`door <= dynamics`)."""
from collections.abc import Callable, Sequence
from pathlib import Path
from hypothesis import strategies as st

from sophios import driver
from sophios.driver.frontdoor import CompositeResolver
from sophios.kernel import abt, dynamics, types
from .harness import dir_val, file_val

__all__ = [
    "FAILURE_BUILDERS",
    "POSITIVE_BUILDERS",
    "build_words_and_numerics_wf",
    "st_runnable_workflow",
]


def _std_task(name: str, tmp_dir: Path) -> abt.Task:
    obj, diags = CompositeResolver(tmp_dir).resolve(name)
    assert isinstance(obj, (abt.ExecTask, abt.ScriptTask)) and not diags, diags
    return obj


def build_std_and_staging_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """All 6 std tools (including shell-metacharacter `append`, `list_files`, `locate`), `StageText`, task `env`, and 0-output `after:`."""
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
        inputs=(abt.PortDecl("greeting", types.STRING), abt.PortDecl("src_file", types.FileT())),
        outputs=(
            abt.OutputDecl("note", types.STRING, abt.ReadCapture(("staged/msg.txt",))),
            abt.OutputDecl("count", types.INT, abt.ReadCapture(("staged/n.txt",))),
            abt.OutputDecl("score", types.FLOAT, abt.ReadCapture(("staged/f.txt",))),
            abt.OutputDecl("ok", types.BOOL, abt.ReadCapture(("staged/b.txt",))),
            abt.OutputDecl("items", types.ListT(types.STRING), abt.ReadCapture(("staged/xs.json",))),
            abt.OutputDecl("counts", types.MapT(types.INT), abt.ReadCapture(("staged/m.json",))),
        ),
        body=(
            'cat > /dev/null\n'
            'printf \'%s:%s\' "${SOPHIOS_TAG:-fallback}" "$(cat staged/in.txt)" > staged/msg.txt\n'
            'printf \'42\\n\' > staged/n.txt\nprintf \'3.25\\n\' > staged/f.txt\nprintf \'true\\n\' > staged/b.txt\n'
            'printf \'["a","b"]\\n\' > staged/xs.json\nprintf \'{"x":1,"y":2}\\n\' > staged/m.json\n'
        ),
        stage=(
            abt.StageText(("staged/in.txt",), (abt.PortRef("greeting"),)),
            abt.StageInput("src_file", ("staged/in_file.txt",)),
        ),
        env=(("SOPHIOS_TAG", ("TAG_", abt.PortRef("greeting"))),),
        stdin=abt.PortRef("src_file"),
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
            abt.Binding(
                "st",
                abt.CallExpr(env_stage, (("greeting", abt.Var("line")),
                             ("src_file", abt.FieldExpr(abt.Var("mk"), "file")))),
                abt.StepMeta("st"),
            ),
        ),
        (
            ("cat_file", abt.FieldExpr(abt.Var("rd"), "stdout")),
            ("echoed", abt.FieldExpr(abt.Var("ec"), "stdout")),
            ("listed_txt", abt.FieldExpr(abt.Var("lf_pat"), "files")),
            ("listed_all", abt.FieldExpr(abt.Var("lf_def"), "files")),
            ("located", abt.FieldExpr(abt.Var("loc"), "file")),
            ("note", abt.FieldExpr(abt.Var("st"), "note")),
            ("count", abt.FieldExpr(abt.Var("st"), "count")),
            ("score", abt.FieldExpr(abt.Var("st"), "score")),
            ("ok", abt.FieldExpr(abt.Var("st"), "ok")),
            ("items", abt.FieldExpr(abt.Var("st"), "items")),
            ("counts", abt.FieldExpr(abt.Var("st"), "counts")),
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
            abt.PortDecl("opts", types.RecordT({
                "b": types.BOOL,
                "o_on": types.opt_t(types.STRING),
                "o_off": types.opt_t(types.STRING),
                "xs": types.ListT(types.INT),
            })),
        ),
        outputs=(abt.OutputDecl("line", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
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
                abt.FlagWord(abt.PortRef("opts", "b"), (abt.LitWord("RB"),)),
                abt.OptWord(abt.PortRef("opts", "o_on"), "v", (abt.LitWord("--o"), abt.HoleWord(abt.PortRef("v")))),
                abt.OptWord(abt.PortRef("opts", "o_off"), "u", (abt.HoleWord(abt.PortRef("u")),)),
                abt.RepeatWord(abt.PortRef("opts", "xs"), "n", (abt.HoleWord(abt.PortRef("n")),)),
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
        "opts": abt.RecordVal({
            "b": abt.BoolVal(True),
            "o_on": abt.InjVal("Some", abt.StringVal("ok")),
            "o_off": abt.InjVal("Null", abt.UNIT_VAL),
            "xs": abt.ListVal((abt.IntVal(1), abt.IntVal(2))),
        }),
    }
    return wf, inputs


_ECHO_STR = abt.ExecTask(
    name="echo_str",
    inputs=(abt.PortDecl("s", types.STRING),),
    outputs=(abt.OutputDecl("out", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
    cmd=abt.Command(abt.LitWord("printf"), (abt.LitWord("%s"), abt.HoleWord(abt.PortRef("s")))),
)
_FMT_INT = abt.ScriptTask(
    name="fmt_int",
    inputs=(abt.PortDecl("n", types.INT),),
    outputs=(abt.OutputDecl("txt", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
    body='printf \'%s\' "$N"\n',
    env=(("N", (abt.PortRef("n"),)),),
)
_MAY_FAIL = abt.ScriptTask(
    name="may_fail",
    inputs=(abt.PortDecl("rc", types.INT),),
    outputs=(abt.OutputDecl("ok", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
    body='printf \'ok\'; exit "$RC"\n',
    env=(("RC", (abt.PortRef("rc"),)),),
)
_MODE_T = types.enum_t("Fast", "Full")
_ROW_L = types.RecordT({"k": types.STRING, "v": types.INT})
_ROW_R = types.RecordT({"rk": types.STRING, "tag": types.STRING})


def build_abt_edge_cases_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Targeted traps: scatter race, Guard skip of failing task, Tolerate+After, Glob dotfiles, JS 'constructor' key, untaken Case field."""
    _ = tmp_dir
    delayed = abt.ScriptTask(
        name="delayed",
        inputs=(abt.PortDecl("n", types.INT), abt.PortDecl("bias", types.INT)),
        outputs=(abt.OutputDecl("txt", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
        body='if [ "$N" = "1" ]; then sleep 0.15; fi\nprintf \'%s:%s\' "$N" "$BIAS"\n',
        env=(("N", (abt.PortRef("n"),)), ("BIAS", (abt.PortRef("bias"),))),
    )
    globber = abt.ScriptTask(
        name="globber",
        inputs=(),
        outputs=(abt.OutputDecl("items", types.ListT(types.FileT()), abt.GlobCapture(("*/*.dat",))),),
        body="mkdir x y; printf b > x/b_2.dat; printf B > x/B_1.dat; printf a > y/a_3.dat; printf x > x/.hidden.dat\n",
    )
    left_rows = abt.ListExpr(
        (
            abt.Lit(abt.RecordVal({"k": abt.StringVal("constructor"), "v": abt.IntVal(1)}), _ROW_L),
            abt.Lit(abt.RecordVal({"k": abt.StringVal("b"), "v": abt.IntVal(2)}), _ROW_L),
        ),
        _ROW_L,
    )
    right_rows = abt.ListExpr(
        (abt.Lit(abt.RecordVal({"rk": abt.StringVal("constructor"), "tag": abt.StringVal("hit")}), _ROW_R),),
        _ROW_R,
    )
    untaken_case = abt.CaseExpr(
        abt.Var("opt_rec"),
        (
            abt.CaseArm("Some", "rec_x", abt.FieldExpr(abt.Var("rec_x"), "a")),
            abt.CaseArm("Null", "_nu", abt.Lit(abt.StringVal("none"))),
        ),
    )
    bindings = (
        abt.Binding(
            "mapped",
            abt.MapExpr(
                "x",
                abt.FieldExpr(abt.CallExpr(delayed, (("n", abt.Var("x")), ("bias", abt.Var("bias")))), "txt"),
                abt.Var("xs"),
            ),
            abt.StepMeta("mapped"),
        ),
        abt.Binding(
            "mapped_empty",
            abt.MapExpr(
                "e",
                abt.FieldExpr(abt.CallExpr(delayed, (("n", abt.Var("e")), ("bias", abt.Var("bias")))), "txt"),
                abt.Var("empty_xs"),
            ),
            abt.StepMeta("mapped_empty"),
        ),
        abt.Binding(
            "skipped",
            abt.GuardExpr(
                abt.PIsTag(abt.PVar("mode"), "Fast"),
                abt.CallExpr(_MAY_FAIL, (("rc", abt.Lit(abt.IntVal(9))),)),
            ),
            abt.StepMeta("skipped"),
        ),
        abt.Binding(
            "tol_null",
            abt.TolerateExpr(frozenset({2}), abt.CallExpr(_MAY_FAIL, (("rc", abt.Lit(abt.IntVal(2))),))),
            abt.StepMeta("tol_null"),
        ),
        abt.Binding(
            "tol_some",
            abt.AfterExpr(
                ("tol_null",),
                abt.TolerateExpr(frozenset({2}), abt.CallExpr(_MAY_FAIL, (("rc", abt.Lit(abt.IntVal(0))),))),
            ),
            abt.StepMeta("tol_some"),
        ),
        abt.Binding("untaken_fld", untaken_case, abt.StepMeta("untaken_fld")),
        abt.Binding(
            "joined",
            abt.GroupByExpr(abt.JoinExpr(left_rows, right_rows, "k", "rk"), "key"),
            abt.StepMeta("joined"),
        ),
        abt.Binding("globs", abt.FieldExpr(abt.CallExpr(globber, ()), "items"), abt.StepMeta("globs")),
    )
    wf = abt.Workflow(
        "abt_edges",
        (
            abt.PortDecl("xs", types.ListT(types.INT)),
            abt.PortDecl("empty_xs", types.ListT(types.INT)),
            abt.PortDecl("bias", types.INT),
            abt.PortDecl("mode", _MODE_T),
            abt.PortDecl("opt_rec", types.opt_t(types.RecordT({"a": types.STRING}))),
        ),
        bindings,
        tuple((b.var, abt.Var(b.var)) for b in bindings),
    )
    inputs: dict[str, abt.Val] = {
        "xs": abt.ListVal((abt.IntVal(1), abt.IntVal(2), abt.IntVal(3))),
        "empty_xs": abt.ListVal(()),
        "bias": abt.IntVal(10),
        "mode": abt.InjVal("Full", abt.UNIT_VAL),
        "opt_rec": abt.InjVal("Null", abt.UNIT_VAL),
    }
    return wf, inputs


def _draw_pred(draw: st.DrawFn) -> abt.Pred:
    atoms: list[abt.Pred] = [
        abt.PVar("flag"),
        abt.PNot(abt.PVar("flag")),
        abt.PIsTag(abt.PVar("mode"), draw(st.sampled_from(("Fast", "Full")))),
        abt.PCmp(
            draw(st.sampled_from(("==", "<", "<="))),
            abt.PIndex(abt.PVar("mp"), abt.PLit(abt.StringVal("k1"))),
            abt.PLit(abt.IntVal(draw(st.integers(0, 10)))),
        ),
        abt.PCmp(">", abt.PLen(abt.PVar("xs")), abt.PLit(abt.IntVal(draw(st.integers(0, 3))))),
        abt.PCmp(">", abt.PLen(abt.PVar("mp")), abt.PLit(abt.IntVal(draw(st.integers(0, 2))))),
        abt.PHas(abt.PVar("mp"), abt.PLit(abt.StringVal(draw(st.sampled_from(("k1", "absent")))))),
    ]
    p = draw(st.sampled_from(atoms))
    if draw(st.booleans()):
        q = draw(st.sampled_from(atoms))
        return abt.PAnd(p, q) if draw(st.booleans()) else abt.POr(p, q)
    return p


_ALL_KINDS: tuple[str, ...] = (
    "map", "guard", "case", "choose", "tolerate", "box", "zip", "product", "flatten", "join",
)
_SUB_MODE_T = types.enum_t("Lo", "Hi")


def _build_constructor_wf(
    name: str,
    kinds: Sequence[str],
    xs_vals: Sequence[int],
    mode_lbl: str,
    sub_mode_lbl: str,
    flag_val: bool,
    k1_val: int,
    *,
    pred_fn: Callable[[], abt.Pred],
    bool_fn: Callable[[], bool],
    int_fn: Callable[[int, int], int],
    rc_fn: Callable[[], int],
    key_fn: Callable[[], str],
    chain_after: bool,
) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    bindings: list[abt.Binding] = []
    have_mapped = False
    for kind in kinds:
        expr: abt.Expr
        if kind == "map":
            call_fmt = abt.FieldExpr(abt.CallExpr(_FMT_INT, (("n", abt.Var("mx")),)), "txt")
            expr = abt.MapExpr("mx", call_fmt, abt.Var("xs"))
            have_mapped = True
        elif kind == "guard":
            body: abt.Expr = (
                abt.MapExpr("gx", abt.Var("gx"), abt.Var("xs"))
                if bool_fn()
                else abt.FieldExpr(abt.CallExpr(_ECHO_STR, (("s", abt.Lit(abt.StringVal("hit"))),)), "out")
            )
            expr = abt.GuardExpr(pred_fn(), body)
        elif kind == "case":
            fast_arm = abt.Lit(abt.IntVal(int_fn(1, 20)))
            nested_full = abt.CaseExpr(
                abt.Var("sub_mode"),
                (
                    abt.CaseArm("Lo", "_l", abt.Lit(abt.IntVal(int_fn(21, 30)))),
                    abt.CaseArm("Hi", "_h", abt.Lit(abt.IntVal(int_fn(31, 40)))),
                ),
            )
            expr = abt.CaseExpr(
                abt.Var("mode"),
                (abt.CaseArm("Fast", "_f", fast_arm), abt.CaseArm("Full", "_u", nested_full)),
            )
        elif kind == "choose":
            if bool_fn():
                expr = abt.ChooseExpr(
                    (abt.ChooseBranch(pred_fn(), abt.MapExpr("c1", abt.Var("c1"), abt.Var("xs"))),),
                    abt.MapExpr("c2", abt.Var("c2"), abt.Var("xs")),
                )
            else:
                expr = abt.ChooseExpr(
                    (abt.ChooseBranch(pred_fn(), abt.Lit(abt.StringVal("yes"))),),
                    abt.Lit(abt.StringVal("no")),
                )
        elif kind == "tolerate":
            expr = abt.TolerateExpr(frozenset({2}), abt.CallExpr(_MAY_FAIL, (("rc", abt.Lit(abt.IntVal(rc_fn()))),)))
        elif kind == "box":
            if bool_fn():
                expr = abt.UnboxExpr(
                    abt.BoxExpr(abt.CallExpr(_ECHO_STR, (("s", abt.Lit(abt.StringVal("boxed"))),))),
                    types.RecordT({"out": types.STRING}),
                )
            else:
                expr = abt.UnboxExpr(abt.BoxExpr(abt.Lit(abt.IntVal(int_fn(-9, 9)))), types.INT)
        elif kind == "zip":
            other = abt.Var("s_map") if have_mapped else abt.Var("xs")
            expr = abt.ZipExpr((abt.Var("xs"), other))
        elif kind == "product":
            expr = abt.ProductExpr((abt.ListExpr((abt.Lit(abt.IntVal(1)),), types.INT), abt.Var("xs")))
        elif kind == "flatten":
            expr = abt.FlattenExpr(abt.ListExpr((abt.Var("xs"), abt.ListExpr((), types.INT)), types.ListT(types.INT)))
        else:
            lrec = abt.Lit(abt.RecordVal({"k": abt.StringVal(key_fn()), "v": abt.IntVal(1)}), _ROW_L)
            rrec = abt.Lit(abt.RecordVal({"rk": abt.StringVal("a"), "tag": abt.StringVal("t")}), _ROW_R)
            joined = abt.JoinExpr(abt.ListExpr((lrec,), _ROW_L), abt.ListExpr((rrec,), _ROW_R), "k", "rk")
            expr = abt.GroupByExpr(joined, "key")
        if bindings and (chain_after or bool_fn()):
            expr = abt.AfterExpr((bindings[-1].var,), expr)
        step_name = f"s_{kind}"
        bindings.append(abt.Binding(step_name, expr, abt.StepMeta(step_name)))
    wf = abt.Workflow(
        name,
        (
            abt.PortDecl("xs", types.ListT(types.INT)),
            abt.PortDecl("mode", _MODE_T),
            abt.PortDecl("sub_mode", _SUB_MODE_T),
            abt.PortDecl("flag", types.BOOL),
            abt.PortDecl("mp", types.MapT(types.INT)),
        ),
        tuple(bindings),
        tuple((b.var, abt.Var(b.var)) for b in bindings),
    )
    inputs: dict[str, abt.Val] = {
        "xs": abt.ListVal(tuple(abt.IntVal(v) for v in xs_vals)),
        "mode": abt.InjVal(mode_lbl, abt.UNIT_VAL),
        "sub_mode": abt.InjVal(sub_mode_lbl, abt.UNIT_VAL),
        "flag": abt.BoolVal(flag_val),
        "mp": abt.MapVal({"k1": abt.IntVal(k1_val)}),
    }
    return wf, inputs


def build_abt_constructors_wf(_tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Deterministic workflow exercising every portable ABT constructor, nested `CaseExpr`, and `AfterExpr`."""
    pred = abt.PAnd(abt.PVar("flag"), abt.PIsTag(abt.PVar("mode"), "Full"))
    return _build_constructor_wf(
        "abt_constructors",
        _ALL_KINDS,
        (1, 2),
        "Full",
        "Hi",
        True,
        4,
        pred_fn=lambda: pred,
        bool_fn=lambda: False,
        int_fn=lambda lo, _hi: lo,
        rc_fn=lambda: 2,
        key_fn=lambda: "a",
        chain_after=True,
    )


@st.composite
def st_runnable_workflow(draw: st.DrawFn) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Generate arbitrary well-typed runnable workflows exercising portable ABT Expr/Pred constructors."""
    xs_vals = draw(st.lists(st.integers(-5, 9), min_size=0, max_size=3))
    mode_lbl = draw(st.sampled_from(("Fast", "Full")))
    sub_mode_lbl = draw(st.sampled_from(("Lo", "Hi")))
    flag_val = draw(st.booleans())
    k1_val = draw(st.integers(0, 10))
    kinds = draw(st.lists(st.sampled_from(_ALL_KINDS), min_size=2, max_size=5, unique=True))
    return _build_constructor_wf(
        "gen_runnable",
        kinds,
        xs_vals,
        mode_lbl,
        sub_mode_lbl,
        flag_val,
        k1_val,
        pred_fn=lambda: _draw_pred(draw),
        bool_fn=lambda: draw(st.booleans()),
        int_fn=lambda lo, hi: draw(st.integers(lo, hi)),
        rc_fn=lambda: draw(st.sampled_from((0, 2))),
        key_fn=lambda: draw(st.sampled_from(("a", "b"))),
        chain_after=False,
    )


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
    ("abt_edge_cases", build_abt_edge_cases_wf),
    ("loops", build_loops_wf),
)


def _single_fail_wf(
    name: str, expr: abt.Expr, inputs: tuple[abt.PortDecl, ...] = (), vals: dict[str, abt.Val] | None = None
) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    wf = abt.Workflow(name, inputs, (abt.Binding("s", expr, abt.StepMeta("s")),), (("r", abt.Var("s")),))
    return wf, vals or {}


def _fail_untolerated_exit() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    out = abt.OutputDecl("o", types.STRING, abt.ReadCapture(abt.StdoutCapture()))
    t = abt.ScriptTask("fail_rc", (), (out,), "exit 2\n")
    return _single_fail_wf("f_rc", abt.TolerateExpr(frozenset({1}), abt.CallExpr(t, ())))


def _fail_ambiguous_opt_glob() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "ambig_glob", (), (abt.OutputDecl("f", types.opt_t(types.FileT()), abt.GlobCapture(("*.out",))),),
        "printf '1' > a.out; printf '2' > b.out\n",
    )
    return _single_fail_wf("f_glob", abt.FieldExpr(abt.CallExpr(t, ()), "f"))


def _fail_over_64kib_text() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "big_txt", (), (abt.OutputDecl("txt", types.STRING, abt.ReadCapture(("big.txt",))),),
        "dd if=/dev/zero bs=1024 count=68 2>/dev/null | tr '\\0' 'a' > big.txt\n",
    )
    return _single_fail_wf("f_64k", abt.FieldExpr(abt.CallExpr(t, ()), "txt"))


def _fail_unbox_mismatch() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    return _single_fail_wf("f_unbox", abt.UnboxExpr(abt.BoxExpr(abt.Lit(abt.IntVal(7))), types.STRING))


def _fail_unbox_deep_mismatch() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    str_list = abt.Lit(abt.ListVal((abt.StringVal("x"),)), types.ListT(types.STRING))
    return _single_fail_wf("f_unbox_deep", abt.UnboxExpr(abt.BoxExpr(str_list), types.ListT(types.INT)))


def _fail_zip_length_mismatch() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    return _single_fail_wf(
        "f_zip",
        abt.ZipExpr((abt.Var("a"), abt.Var("b"))),
        (abt.PortDecl("a", types.ListT(types.INT)), abt.PortDecl("b", types.ListT(types.INT))),
        {"a": abt.ListVal((abt.IntVal(1), abt.IntVal(2))), "b": abt.ListVal((abt.IntVal(1),))},
    )


def _fail_pred_index_oob() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    pred = abt.PCmp("==", abt.PIndex(abt.PVar("xs"), abt.PLit(abt.IntVal(5))), abt.PLit(abt.IntVal(1)))
    return _single_fail_wf(
        "f_oob",
        abt.GuardExpr(pred, abt.Lit(abt.IntVal(1))),
        (abt.PortDecl("xs", types.ListT(types.INT)),),
        {"xs": abt.ListVal((abt.IntVal(1),))},
    )


def _fail_tolerated_missing_list_read() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    t = abt.ScriptTask(
        "miss_read", (), (abt.OutputDecl("o", types.ListT(types.INT), abt.ReadCapture(("nope.json",))),), "true\n"
    )
    return _single_fail_wf("f_miss_read", abt.TolerateExpr(frozenset({1}), abt.CallExpr(t, ())))


def _fail_read_extra_record_field() -> tuple[abt.Workflow, dict[str, abt.Val]]:
    rec_t = types.RecordT({"a": types.INT})
    t = abt.ScriptTask(
        "extra_rec", (), (abt.OutputDecl("r", rec_t, abt.ReadCapture(abt.StdoutCapture())),),
        'printf \'{"a":1,"b":2}\'\n',
    )
    return _single_fail_wf("f_extra_rec", abt.FieldExpr(abt.CallExpr(t, ()), "r"))


FAILURE_BUILDERS: tuple[
    tuple[str, Callable[[], tuple[abt.Workflow, dict[str, abt.Val]]], type[dynamics.RuntimeFailure]], ...
] = (
    ("task_failed_untolerated", _fail_untolerated_exit, dynamics.TaskFailed),
    ("capture_failed_ambiguous_glob", _fail_ambiguous_opt_glob, dynamics.CaptureFailed),
    ("capture_failed_over_64kib", _fail_over_64kib_text, dynamics.CaptureFailed),
    ("capture_failed_tolerated_list_read", _fail_tolerated_missing_list_read, dynamics.CaptureFailed),
    ("capture_failed_extra_record_field", _fail_read_extra_record_field, dynamics.CaptureFailed),
    ("eval_error_unbox_mismatch", _fail_unbox_mismatch, dynamics.EvalError),
    ("eval_error_unbox_deep_mismatch", _fail_unbox_deep_mismatch, dynamics.EvalError),
    ("eval_error_zip_mismatch", _fail_zip_length_mismatch, dynamics.EvalError),
    ("eval_error_pred_index_oob", _fail_pred_index_oob, dynamics.EvalError),
)
