"""PR 3A-1 proof gates: CWL corpus import census, cwltool --validate, and one-way soundness vs dynamics."""
from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
import pytest

from sophios import diagnostics, driver, std
from sophios.doors.cwl import CwlBackdoor, CwlImporter, decode_cwl, encode_cwl
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, dynamics, statics, types
from sophios.surface import python_api as py

_HAS_CWLTOOL = sys.platform != "win32" and shutil.which("cwltool") is not None


def _run_cwltool(cwl_path: Path, job: Mapping[str, Any], tmp_path: Path) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / f"{cwl_path.stem}_job.json"
    job_path.write_text(json.dumps(dict(job)), encoding="utf-8")
    out_dir = tmp_path / f"{cwl_path.stem}_out"
    out_dir.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["cwltool", "--no-container", "--quiet", "--outdir", str(out_dir), str(cwl_path), str(job_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cwltool failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return dict(json.loads(proc.stdout))


def _validate_cwl(cwl_path: Path) -> None:
    if not _HAS_CWLTOOL:
        return
    proc = subprocess.run(["cwltool", "--validate", str(cwl_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"cwltool --validate failed on {cwl_path}:\n{proc.stderr}"


def _assert_no_sophios_keys(files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        assert "sophios:" not in text, f"Proprietary sophios: key leaked into {rel}"


def _file_val(p: Path) -> abt.FileVal:
    return abt.FileVal(str(p), p.name, hashlib.sha256(p.read_bytes()).hexdigest())


class _PosixExec:
    """Minimal local POSIX TaskExecutor for non-containerized one-way soundness oracle runs."""

    def __init__(self, workroot: Path) -> None:
        self._root = workroot
        self._n = 0

    def _render_tmpl(self, tmpl: abt.Template, args: Mapping[str, abt.Val]) -> str:
        out: list[str] = []
        for part in tmpl:
            if isinstance(part, str):
                out.append(part)
            else:
                out.append(self._val_str(args[part.port], part.field))
        return "".join(out)

    @classmethod
    def _val_str(cls, val: abt.Val, field: str | None = None) -> str:
        if isinstance(val, abt.InjVal) and val.label == "Some":
            return cls._val_str(val.payload, field)
        if isinstance(val, abt.FileVal):
            return val.basename if field == "basename" else val.loc
        if isinstance(val, abt.DirVal):
            return Path(val.loc).name if field == "basename" else val.loc
        if isinstance(val, abt.StringVal):
            return val.value
        if isinstance(val, abt.IntVal):
            return str(val.value)
        if isinstance(val, abt.FloatVal):
            return str(val.value)
        if isinstance(val, abt.BoolVal):
            return "true" if val.value else "false"
        return ""

    def _render_word(self, word: abt.Word, args: Mapping[str, abt.Val], bound: Mapping[str, abt.Val] | None = None) -> list[str]:
        cur = dict(args) | (dict(bound) if bound else {})
        match word:
            case abt.LitWord(s):
                return [s]
            case abt.HoleWord(ref):
                return [self._val_str(cur[ref.port], ref.field)]
            case abt.JoinWord(parts):
                return ["".join(self._render_word(p, cur)[0] for p in parts)]
            case abt.OptFlagWord(port, words):
                v = cur[port]
                if isinstance(v, abt.BoolVal):
                    return [a for w in words for a in self._render_word(w, cur)] if v.value else []
                if isinstance(v, abt.InjVal) and v.label == "Some":
                    return [a for w in words for a in self._render_word(w, cur, {port: v.payload})]
                return []
            case abt.RepeatWord(port, words):
                lv = cur[port]
                assert isinstance(lv, abt.ListVal)
                return [a for item in lv.items for w in words for a in self._render_word(w, cur, {port: item})]
            case _:
                raise AssertionError(word)

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.Ok | dynamics.Fail:
        self._n += 1
        wd = self._root / f"exec_{self._n}"
        wd.mkdir(parents=True, exist_ok=True)
        if isinstance(task, (abt.ExecTask, abt.ScriptTask)):
            for st in task.stage:
                if isinstance(st, abt.StageInput):
                    src = Path(self._val_str(args[st.port]))
                    dst = wd / self._render_tmpl(st.as_name, args)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                else:
                    dst = wd / self._render_tmpl(st.name, args)
                    dst.write_text(self._render_tmpl(st.content, args), encoding="utf-8")
        if isinstance(task, abt.ExecTask):
            assert isinstance(task.cmd, abt.Command)
            argv = [a for w in (task.cmd.program, *task.cmd.args) for a in self._render_word(w, args)]
        elif isinstance(task, abt.ScriptTask):
            sp = wd / "_script.sh"
            sp.write_text(self._render_tmpl(task.body, args), encoding="utf-8")
            argv = [*task.interp, str(sp)]
        else:
            return dynamics.Fail(dynamics.EvalError("UNSUPPORTED_POSIX_TASK"))
        proc = subprocess.run(argv, cwd=wd, capture_output=True, check=False)
        if proc.returncode != 0:
            return dynamics.Fail(dynamics.TaskFailed(step_id, proc.returncode))
        (wd / "stdout").write_bytes(proc.stdout)
        (wd / "stderr").write_bytes(proc.stderr)
        outs: dict[str, abt.Val] = {}
        for out in task.outputs:
            match out.capture:
                case abt.StdoutCapture():
                    outs[out.name] = _file_val(wd / "stdout")
                case abt.StderrCapture():
                    outs[out.name] = _file_val(wd / "stderr")
                case abt.TextOfCapture(tsrc):
                    p = wd / (
                        "stdout"
                        if isinstance(tsrc, abt.StdoutCapture)
                        else ("stderr" if isinstance(tsrc, abt.StderrCapture) else self._render_tmpl(tsrc, args))
                    )
                    outs[out.name] = abt.StringVal(p.read_text(encoding="utf-8"))
                case abt.GlobCapture(tmpl) | abt.PathCapture(tmpl):
                    pat = self._render_tmpl(tmpl, args)
                    hits = sorted(wd.glob(pat), key=lambda x: x.relative_to(wd).as_posix())
                    if isinstance(out.typ, types.ListT):
                        outs[out.name] = abt.ListVal(tuple(_file_val(h) for h in hits))
                    elif isinstance(out.typ, types.SumT) and types.is_opt(out.typ):
                        outs[out.name] = abt.InjVal("Null", abt.UNIT_VAL) if not hits else abt.InjVal(
                            "Some", _file_val(hits[0]))
                    else:
                        if len(hits) != 1:
                            return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name))
                        outs[out.name] = _file_val(hits[0])
                case _:
                    return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name))
        return dynamics.Ok(abt.RecordVal(outs))


@pytest.mark.fast
def test_cwl_door_validate_mixed_targets_and_std(tmp_path: Path) -> None:
    """0.2.0 .wic & Python workflows calling std/*.wic, portable .cwl, Opaque .cwl, CWL Workflow, and hyphenated tools validate."""
    v1 = tmp_path / "v1"
    v2 = tmp_path / "v2"
    v1.mkdir()
    v2.mkdir()
    decl_cwl = (
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "inputs:\n  msg:\n    type: string\n    inputBinding: { position: 1 }\n"
        "outputs:\n  out-file:\n    type: stdout\nstdout: out.txt\n"
    )
    opaque_cwl = (
        "cwlVersion: v1.2\nclass: ExpressionTool\n"
        "requirements: [{ class: InlineJavascriptRequirement }]\n"
        "inputs: { x: string }\noutputs: { y: string }\n"
        'expression: "${ return { y: inputs.x + \'_ok\' }; }"\n'
    )
    sub_wf_cwl = (
        "cwlVersion: v1.2\nclass: Workflow\n"
        "inputs: { msg: string }\noutputs:\n  out: { type: File, outputSource: s/out-file }\n"
        "steps:\n  s:\n    run: my-tool.cwl\n    in: { msg: msg }\n    out: [out-file]\n"
    )
    (v1 / "my-tool.cwl").write_text(decl_cwl, encoding="utf-8")
    (v2 / "my-tool.cwl").write_text(opaque_cwl, encoding="utf-8")
    (v1 / "sub.cwl").write_text(sub_wf_cwl, encoding="utf-8")

    # Python API: same-stem tools in v1/ and v2/, hyphenated output port, and std/cat
    t1 = driver.load("v1/my-tool.cwl", base_dir=tmp_path)
    t2 = driver.load("v2/my-tool.cwl", base_dir=tmp_path)
    cat_t = driver.load("cat", base_dir=tmp_path)
    assert t1.name == "my_tool" and t1.ref == "v1/my-tool.cwl"
    assert isinstance(t1.to_kernel(), abt.ExecTask)
    assert isinstance(t2.to_kernel(), abt.OpaqueTask)

    wf_in = py.Inputs(msg=py.Types.String())
    s1 = py.Step(t1, name="step_v1").bind(msg=wf_in.msg)
    s2 = py.Step(cat_t, name="read_it").bind(file=s1.outputs["out-file"])
    s3 = py.Step(t2, name="step_v2").bind(x=s2.outputs.stdout)
    wf_py = py.Workflow("mixed_py", inputs=wf_in, steps=[s1, s2, s3], outputs=py.Outputs(res=s3.outputs.y))
    res_py = driver.compile_workflow(wf_py.to_kernel(), target="cwl", out_dir=tmp_path / "out_py")
    assert res_py.ok and res_py.artifact is not None and res_py.root_path is not None
    _assert_no_sophios_keys(res_py.artifact.files)
    _validate_cwl(res_py.root_path)

    # .wic calling CWL Workflow + std/cat
    wic_path = tmp_path / "call_sub.wic"
    wic_path.write_text(
        "workflow: call_cwl_wf\ninputs:\n  msg: String\nsteps:\n"
        "  run_sub:\n    run: v1/sub.cwl\n    in: { msg: !* msg }\n    out: { out: !& f }\n"
        "  show:\n    run: cat\n    in: { file: !* f }\n    out: { stdout: !& txt }\n"
        "outputs:\n  txt: !* txt\n",
        encoding="utf-8",
    )
    res_wic = driver.compile_workflow(wic_path, target="cwl", out_dir=tmp_path / "out_wic")
    assert res_wic.ok and res_wic.artifact is not None and res_wic.root_path is not None
    _assert_no_sophios_keys(res_wic.artifact.files)
    _validate_cwl(res_wic.root_path)


@pytest.mark.skipif(not _HAS_CWLTOOL, reason="cwltool unavailable on this platform")
def test_cwl_door_real_cwltool_soundness_vs_dynamics(tmp_path: Path) -> None:
    """Real cwltool execution matches kernel.dynamics up to observable_equiv across control, map/zip, tolerate, and globs."""
    # 1. std/touch -> std/append -> std/cat (File staging + TextOf UTF-8)
    wf1_path = tmp_path / "std_chain.wic"
    wf1_path.write_text(
        "workflow: std_chain\ninputs:\n  fname: String\n  line: String\nsteps:\n"
        "  mk:\n    run: touch\n    in: { filename: !* fname }\n    out: { file: !& f0 }\n"
        "  add:\n    run: append\n    in: { file: !* f0, str: !* line }\n    out: { file: !& f1 }\n"
        "  rd:\n    run: cat\n    in: { file: !* f1 }\n    out: { stdout: !& text }\n"
        "outputs:\n  text: !* text\n",
        encoding="utf-8",
    )
    r1 = driver.compile_workflow(wf1_path, target="cwl", out_dir=tmp_path / "cwl1")
    assert r1.ok and r1.workflow is not None and r1.root_path is not None
    in1 = {"fname": abt.StringVal("note.txt"), "line": abt.StringVal("hello café")}
    oracle1 = dynamics.evaluate_workflow(r1.workflow, in1, _PosixExec(tmp_path / "ora1"))
    assert isinstance(oracle1, dynamics.Ok)
    raw1 = _run_cwltool(r1.root_path, {"fname": "note.txt", "line": "hello café"}, tmp_path / "run1")
    out1_t = types.RecordT(statics.check_workflow(r1.workflow).output_types)
    assert dynamics.observable_equiv(decode_cwl(raw1, out1_t), oracle1.value)

    # 2. Lockstep map + when + tolerate + Enum match + Glob code-point sort
    wf2_path = tmp_path / "rich.wic"
    (tmp_path / "mk_or_fail.wic").write_text(
        "tool: mk_or_fail\ninputs:\n  code: Int\n  tag: String\noutputs:\n"
        '  out: String text from stdout\nscript: |\n  echo "{tag}"\n  exit {code}\n',
        encoding="utf-8",
    )
    (tmp_path / "make_many.wic").write_text(
        "tool: make_many\ninputs:\n  dummy: String\noutputs:\n"
        '  files: List(File) from "*.dat"\nscript: |\n  printf b > b.dat\n  printf a > a.dat\n',
        encoding="utf-8",
    )
    wf2_path.write_text(
        "workflow: rich_ops\n"
        "inputs:\n  codes: List(Int)\n  tags: List(String)\n  mode: Enum(Fast, Full)\n"
        "steps:\n"
        "  paired:\n"
        "    run: mk_or_fail.wic\n"
        "    map: { over: [!* codes, !* tags], as: [!& c, !& tg] }\n"
        "    on_failure: { tolerate: [1] }\n"
        "    in: { code: !* c, tag: !* tg }\n"
        "    out: { out: !& results }\n"
        "  picked:\n"
        "    match:\n"
        "      on: !* mode\n"
        "      cases:\n"
        "        Fast: { run: echo, in: { message: fast } }\n"
        "        Full: { run: echo, in: { message: full } }\n"
        "    out: { stdout: !& mode_file }\n"
        "  globbed:\n"
        "    run: make_many.wic\n"
        '    when: "mode == .Full"\n'
        "    in: { dummy: ok }\n"
        "    out: { files: !& sorted_files }\n"
        "outputs:\n  results: !* results\n  mode_file: !* mode_file\n  sorted_files: !* sorted_files\n",
        encoding="utf-8",
    )
    r2 = driver.compile_workflow(wf2_path, target="cwl", out_dir=tmp_path / "cwl2")
    assert r2.ok and r2.workflow is not None and r2.root_path is not None
    in2: dict[str, abt.Val] = {
        "codes": abt.ListVal((abt.IntVal(0), abt.IntVal(1))),
        "tags": abt.ListVal((abt.StringVal("ok"), abt.StringVal("fail"))),
        "mode": abt.InjVal("Full", abt.UNIT_VAL),
    }
    oracle2 = dynamics.evaluate_workflow(r2.workflow, in2, _PosixExec(tmp_path / "ora2"))
    assert isinstance(oracle2, dynamics.Ok)
    cwl_in2 = {p.name: encode_cwl(in2[p.name], p.typ) for p in r2.workflow.inputs}
    raw2 = _run_cwltool(r2.root_path, cwl_in2, tmp_path / "run2")
    out2_t = types.RecordT(statics.check_workflow(r2.workflow).output_types)
    assert dynamics.observable_equiv(decode_cwl(raw2, out2_t), oracle2.value)


@pytest.mark.fast
def test_cwl_door_injectivity_refusals_and_cycle_detection(tmp_path: Path) -> None:
    """Non-injective types (E303), foreign Opaque (E301), reserved Code/loop (E302), and .wic cycles (E102) fail loudly."""
    bd = CwlBackdoor()
    # Injective unions pass
    assert bd.check_type(types.SumT({"File": types.FileT(), "Dir": types.DirT()})) == ()
    assert bd.check_type(types.opt_t(types.SumT({"Bool": types.BOOL, "List": types.ListT(types.STRING)}))) == ()
    # Non-injective types fail with E303
    for bad_t in (
        types.opt_t(types.opt_t(types.INT)),
        types.SumT({"String": types.STRING, "Enum": types.enum_t("A", "B")}),
        types.SumT({"A": types.ListT(types.INT), "B": types.ListT(types.STRING)}),
        types.MapT(types.FileT()),
    ):
        ds = bd.check_type(bad_t)
        assert ds and ds[0].code is diagnostics.Code.E303

    # Foreign Opaque("nextflow") -> E301
    nf_task = abt.OpaqueTask("nf_proc", "nextflow", {}, (abt.PortDecl("x", types.INT),),
                             (abt.OutputDecl("y", types.INT),))
    wf_nf = abt.Workflow(
        "w_nf",
        (abt.PortDecl("x", types.INT),),
        (abt.Binding("s", abt.CallExpr(nf_task, (("x", abt.Var("x")),)), abt.StepMeta("s")),),
        (("y", abt.FieldExpr(abt.Var("s"), "y")),),
    )
    rep_nf = bd.compile(wf_nf)
    assert isinstance(rep_nf, Refused) and rep_nf.diagnostics[0].code is diagnostics.Code.E301

    # Reserved CodeTask & LoopExpr -> E302
    code_task = abt.CodeTask("py_fn", "python", "m:f", (abt.PortDecl("x", types.INT),),
                             (abt.OutputDecl("y", types.INT),))
    wf_code = abt.Workflow(
        "w_code",
        (abt.PortDecl("x", types.INT),),
        (abt.Binding("s", abt.CallExpr(code_task, (("x", abt.Var("x")),)), abt.StepMeta("s")),),
        (("y", abt.FieldExpr(abt.Var("s"), "y")),),
    )
    rep_code = bd.compile(wf_code)
    assert isinstance(rep_code, Refused) and rep_code.diagnostics[0].code is diagnostics.Code.E302

    wf_loop = abt.Workflow(
        "w_loop",
        (abt.PortDecl("x", types.INT),),
        (
            abt.Binding(
                "s",
                abt.LoopExpr(abt.Var("x"), 3, "i", abt.PCmp(
                    ">=", abt.PVar("i"), abt.PLit(abt.IntVal(3))), abt.Var("i")),
                abt.StepMeta("s"),
            ),
        ),
        (("y", abt.Var("s")),),
    )
    rep_loop = bd.compile(wf_loop)
    assert isinstance(rep_loop, Refused) and rep_loop.diagnostics[0].code is diagnostics.Code.E302

    # Cross-workflow cycle -> E102
    (tmp_path / "a.wic").write_text("workflow: a\nsteps:\n  s: { run: b.wic }\noutputs: {}\n", encoding="utf-8")
    (tmp_path / "b.wic").write_text("workflow: b\nsteps:\n  s: { run: a.wic }\noutputs: {}\n", encoding="utf-8")
    cyc = driver.compile_workflow(tmp_path / "a.wic", target="cwl")
    assert not cyc.ok and any(d.code is diagnostics.Code.E102 for d in cyc.diagnostics)

    # All 6 packaged std/*.wic tools load cleanly
    for name in sorted(std.STD_TOOLS):
        lt = driver.load(name, base_dir=tmp_path)
        assert lt.ref == name and isinstance(lt.to_kernel(), (abt.ExecTask, abt.ScriptTask))


def test_opaque_cwl_narrow_numeric_bridge(tmp_path: Path) -> None:
    """Calling an Opaque('cwl') tool with int?/float ports passes cwltool --validate and executes."""
    tool_cwl = tmp_path / "scale.cwl"
    tool_cwl.write_text(
        "cwlVersion: v1.2\n"
        "class: ExpressionTool\n"
        "requirements:\n"
        "  InlineJavascriptRequirement: {}\n"
        "inputs:\n"
        "  count:\n"
        "    type: ['null', int]\n"
        "outputs:\n"
        "  score:\n"
        "    type: float\n"
        "expression: '${ return {score: (inputs.count || 0) * 1.5}; }'\n",
        encoding="utf-8",
    )
    wf_wic = tmp_path / "use_scale.wic"
    wf_wic.write_text(
        "workflow: use_scale\n"
        "inputs:\n"
        "  n: Opt(Int)\n"
        "steps:\n"
        "  s:\n"
        "    run: scale.cwl\n"
        "    in:\n"
        "      count: !* n\n"
        "    out:\n"
        "      score: !& sc\n"
        "outputs:\n"
        "  score: !* sc\n",
        encoding="utf-8",
    )
    res = driver.compile_workflow(wf_wic, target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None and res.artifact is not None
    _assert_no_sophios_keys(res.artifact.files)
    _validate_cwl(res.root_path)
    if _HAS_CWLTOOL:
        out = _run_cwltool(res.root_path, {"n": 4}, tmp_path / "run")
        assert out["score"] == pytest.approx(6.0)


@pytest.mark.cwl_corpus
def test_cwl_corpus_import_census() -> None:
    """Import every valid .cwl file across sophios, image-workflows, mm-workflows, and biobb_adapters."""
    imp = CwlImporter()
    bd = CwlBackdoor()
    axle = Path(__file__).resolve().parents[3]
    # Note: worktrees sit under sophios-worktrees/<name>/sophios, while sibling repos sit under Axle/
    if axle.name == "sophios-worktrees":
        axle = axle.parent
    checked_any = False
    for repo, expect_all_exec in (("image-workflows", True), ("biobb_adapters", True), ("mm-workflows", False)):
        root = axle / repo
        if not root.is_dir():
            continue
        checked_any = True
        cwls = [p for p in sorted(root.rglob("*.cwl")) if ".git" not in p.parts and "autogenerated" not in p.parts]
        assert cwls, f"No .cwl files found in {root}"
        for p in cwls:
            t, ds = imp.load(p, p.name)
            assert not ds and t is not None, f"Failed importing {p}: {ds}"
            if expect_all_exec:
                assert isinstance(t, abt.ExecTask), f"Expected portable ExecTask for {p}, got {type(t).__name__}"
            if p.name == "config_tag_pdb.cwl":
                for port in t.inputs:
                    assert bd.check_type(port.typ) == (), f"Expected injective port {port.name}: {port.typ}"
    # Built-in sophios/cwl_adapters (always present even in isolated wheel tests)
    repo_root = Path(__file__).resolve().parents[2]
    adapters = repo_root / "cwl_adapters"
    if adapters.is_dir():
        checked_any = True
        for p in sorted(adapters.glob("*.cwl")):
            t, ds = imp.load(p, p.name)
            assert not ds and isinstance(t, (abt.ExecTask, abt.OpaqueTask)), f"Failed {p}: {ds}"
    assert checked_any
