"""End-to-end tests for `StageData`, `.wic` `python:` `CodeTask`, `lower_code_task`, and `@task`."""
from dataclasses import dataclass
import enum
import json
import os
from pathlib import Path
import subprocess
from typing import Annotated

import pytest

from properties.doors.harness import (
    CWL_ADAPTER,
    HAS_CWLTOOL,
    LocalOracleExec,
    assert_one_way_conformance,
    dir_val,
    validate_cwl,
)
from sophios import diagnostics, driver
from sophios.api.python import Inputs, Needs, Outputs, StageData, Step, Tool, Workflow, read, task
from sophios.api.python import types as T
from sophios.doors.cwl import CwlBackdoor, decode_cwl, encode_cwl
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused, lower_tolerate_workflows
from sophios.kernel import abt, dynamics, statics, types
from sophios.surface import lift, wic


class _Mode(enum.Enum):
    Fast = "fast"
    Slow = "slow"


@dataclass
class _Cfg:
    scale: float
    tags: list[str]


@dataclass
class _ProcOut:
    out_file: Annotated[Path, T.File]
    note: str
    opt_copy: Annotated[Path, T.File] | None


@task(needs=Needs(cores=1), labels=["py"])
def _list_subdirs(root: Annotated[Path, T.Dir], limit: int = 10) -> list[Annotated[Path, T.Dir]]:
    return sorted(p for p in root.iterdir() if p.is_dir())[:limit]


@task
def _process_dir(
    sample: Annotated[Path, T.Dir],
    cfg: _Cfg,
    mode: _Mode = _Mode.Fast,
    extra: dict[str, int] | None = None,
) -> _ProcOut:
    out_path = Path(f"{sample.name}.out.txt")
    extra_sum = sum(extra.values()) if extra else 0
    out_path.write_text(f"{sample.name}:{mode.name}:{cfg.scale}:{','.join(cfg.tags)}:{extra_sum}", encoding="utf-8")
    opt_path: Path | None = None
    if mode is _Mode.Slow:
        opt_path = Path(f"{sample.name}.copy.txt")
        opt_path.write_text("copy", encoding="utf-8")
    return _ProcOut(out_file=out_path, note=f"ok:{sample.name}", opt_copy=opt_path)


@task
def _touch_none(msg: str) -> None:
    assert msg


@pytest.mark.fast
def test_stage_data_roundtrip_oracle_and_doors(tmp_path: Path) -> None:
    """`StageData` round-trips through `.wic`, runs on oracle + CWL, compiles on Nextflow, and rejects File/Dir."""
    shape_t = T.Sum(circle=T.Float, rect=T.Int)
    t_in = Inputs(
        msg=T.String,
        cfg=T.Record(n=T.Int, xs=T.List(T.String)),
        weights=T.Map(T.Int),
        opt_s=T.Opt(T.String),
        shape=shape_t,
    )
    tool = Tool(
        "echo_data",
        inputs=t_in,
        outputs=Outputs(
            msg=read("out_msg.txt"),
            cfg=read("out_cfg.json", T.Record(n=T.Int, xs=T.List(T.String))),
            weights=read("out_w.json", T.Map(T.Int)),
            opt_s=read("out_opt.json", T.Opt(T.String)),
            shape=read("out_sh.json", shape_t),
        ),
        stage=[
            StageData(t_in.msg, "in_msg.txt"),
            StageData(t_in.cfg, "in_cfg.json"),
            StageData(t_in.weights, "in_w.json"),
            StageData(t_in.opt_s, "in_opt.json"),
            StageData(t_in.shape, "in_sh.json"),
        ],
        script=(
            "cp in_msg.txt out_msg.txt\n"
            "cp in_cfg.json out_cfg.json\n"
            "cp in_w.json out_w.json\n"
            "cp in_opt.json out_opt.json\n"
            "cp in_sh.json out_sh.json\n"
        ),
    )
    reloaded_tool, diags = wic.from_wic(tool.write())
    assert not diags and reloaded_tool == tool.to_kernel()

    wf_in = Inputs(
        msg=T.String,
        cfg=T.Record(n=T.Int, xs=T.List(T.String)),
        weights=T.Map(T.Int),
        opt_s=T.Opt(T.String),
        shape=shape_t,
    )
    step = Step("s", tool).bind(
        msg=wf_in.msg, cfg=wf_in.cfg, weights=wf_in.weights, opt_s=wf_in.opt_s, shape=wf_in.shape,
    )
    wf_out = Outputs(msg=step.msg, cfg=step.cfg, weights=step.weights, opt_s=step.opt_s, shape=step.shape)
    wf = Workflow("stage_data_wf", inputs=wf_in, steps=[step], outputs=wf_out).to_kernel()
    args: dict[str, abt.Val] = {
        "msg": abt.StringVal("hello\nworld"),
        "cfg": abt.RecordVal({"n": abt.IntVal(3), "xs": abt.ListVal((abt.StringVal("a"), abt.StringVal("b")))}),
        "weights": abt.MapVal({"k": abt.IntVal(7)}),
        "opt_s": abt.InjVal("Some", abt.StringVal("present")),
        "shape": abt.InjVal("circle", abt.FloatVal(2.5)),
    }
    oracle_res = dynamics.evaluate_workflow(wf, args, LocalOracleExec(tmp_path / "ora"))
    assert oracle_res == dynamics.Ok(abt.RecordVal(args))

    nf_rep = NextflowBackdoor().compile(wf)
    assert isinstance(nf_rep, Lowered) and any("_nf_stage_data" in v for v in nf_rep.artifact.files.values())
    assert_one_way_conformance(CWL_ADAPTER, wf, args, tmp_path / "cwl")

    bad_in = Inputs(f=T.File)
    with pytest.raises(diagnostics.SophiosError) as exc_info:
        Tool("bad_sd", inputs=bad_in, outputs=Outputs(), stage=[StageData(bad_in.f, "f.dat")], command=["true"])
    assert exc_info.value.diagnostic.code is diagnostics.Code.E203


@pytest.mark.fast
def test_codetask_and_at_task_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`@task` is directly callable, round-trips `.wic` `python:`, compiles on CWL/NF, and preserves `Dir` basenames."""
    tests_dir = str(Path(__file__).resolve().parents[2])
    src_dir = str(Path(__file__).resolve().parents[3] / "src")
    py_path = os.pathsep.join([src_dir, tests_dir, *(p for p in [os.environ.get("PYTHONPATH", "")] if p)])
    monkeypatch.setenv("PYTHONPATH", py_path)

    assert _touch_none("ok") is None
    assert isinstance(_list_subdirs, Tool) and isinstance(_list_subdirs.to_kernel(), abt.CodeTask)

    # Round-trip `.wic` `python:` tool doc.
    reloaded, rdiags = wic.from_wic(_process_dir.write())
    assert not rdiags and reloaded == _process_dir.to_kernel()

    wf_in = Inputs(
        root=T.Dir,
        cfg=T.Record(scale=T.Float, tags=T.List(T.String)),
        extra=T.Opt(T.Map(T.Int)),
    )
    dirs = Step("dirs", _list_subdirs).bind(root=wf_in.root)
    proc = Step("proc", _process_dir).each(sample=dirs).bind(cfg=wf_in.cfg, extra=wf_in.extra)
    done = Step("done", _touch_none).bind(msg="hi")
    wf_out = Outputs(files=proc.out_file, notes=proc.note, copies=proc.opt_copy)
    wf_obj = Workflow("py_wf", inputs=wf_in, steps=[dirs, proc, done], outputs=wf_out)
    wf = wf_obj.to_kernel()
    lifted, ldiags = lift.to_wic_doc(wf)
    assert lifted is not None and not ldiags
    assert abt.alpha_equiv(wf, Workflow.load(text=wic.write_wic(lifted)).to_kernel())

    # Prepare real input dirs with distinct basenames.
    root_dir = tmp_path / "cohort"
    (root_dir / "PAT_001").mkdir(parents=True)
    (root_dir / "PAT_002").mkdir(parents=True)
    (root_dir / "PAT_001" / "slice.dcm").write_text("d1", encoding="utf-8")
    (root_dir / "PAT_002" / "slice.dcm").write_text("d2", encoding="utf-8")
    args: dict[str, abt.Val] = {
        "root": dir_val(root_dir),
        "cfg": abt.RecordVal({"scale": abt.FloatVal(1.5), "tags": abt.ListVal((abt.StringVal("t1"),))}),
        "extra": abt.InjVal("Some", abt.MapVal({"a": abt.IntVal(4)})),
    }
    ora = dynamics.evaluate_workflow(wf, args, LocalOracleExec(tmp_path / "ora"))
    assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
    assert ora.value.fields["notes"] == abt.ListVal((abt.StringVal("ok:PAT_001"), abt.StringVal("ok:PAT_002")))
    files_v = ora.value.fields["files"]
    assert isinstance(files_v, abt.ListVal) and len(files_v.items) == 2
    file_items = [f for f in files_v.items if isinstance(f, abt.FileVal)]
    assert [f.basename for f in file_items] == ["PAT_001.out.txt", "PAT_002.out.txt"]
    assert Path(file_items[0].loc).read_text(encoding="utf-8") == "PAT_001:Fast:1.5:t1:4"
    assert ora.value.fields["copies"] == abt.ListVal(
        (abt.InjVal("Null", abt.UNIT_VAL), abt.InjVal("Null", abt.UNIT_VAL))
    )

    assert isinstance(NextflowBackdoor().compile(wf), Lowered)
    for spec, exp_codes, nf_needle in (
        ("1-125", 126, "-ge 1"),
        ("any", 256, '-ne 0 ]; then printf'),
    ):
        tol_step = Step("proc_tol", _process_dir, tolerate=spec).each(sample=dirs).bind(
            cfg=wf_in.cfg, extra=wf_in.extra,
        )
        tol_wf = Workflow("py_tol_wf", inputs=wf_in, steps=[dirs, tol_step], outputs=Outputs()).to_kernel()
        tol_lifted, tol_ldiags = lift.to_wic_doc(tol_wf)
        assert tol_lifted is not None and not tol_ldiags
        assert abt.alpha_equiv(tol_wf, Workflow.load(text=wic.write_wic(tol_lifted)).to_kernel())
        tol_cwl = CwlBackdoor().compile(tol_wf)
        assert isinstance(tol_cwl, Lowered)
        assert all(len(Path(fn).name) < 100 for fn in tol_cwl.artifact.files)
        assert "py_tol_wf~proc_tol~proc_tol.cwl" in tol_cwl.artifact.files
        assert any(f"- {exp_codes - 1}\n" in src and "successCodes:" in src for src in tol_cwl.artifact.files.values())
        tol_nf = NextflowBackdoor().compile(tol_wf)
        assert isinstance(tol_nf, Lowered)
        nf_texts = list(tol_nf.artifact.files.values())
        assert any(nf_needle in src and "sophios-tolerated" in src for src in nf_texts)
        assert not any(
            "arity: '1'" in ln and "optional: true" in ln
            for src in nf_texts
            for ln in src.splitlines()
        )
    pkg_dir = tmp_path / "cwl_pkg"
    comp = driver.compile_workflow(wf, target="cwl", out=pkg_dir)
    assert comp.ok and comp.root_path is not None
    validate_cwl(comp.root_path)
    if HAS_CWLTOOL:
        job_path = tmp_path / "job.json"
        job_path.write_text(
            json.dumps({inp.name: encode_cwl(args[inp.name], inp.typ) for inp in wf.inputs}),
            encoding="utf-8",
        )
        out_dir = tmp_path / "cwl_out"
        out_dir.mkdir()
        run_res = subprocess.run(
            [
                "cwltool", "--no-container", "--quiet",
                "--preserve-environment", "PYTHONPATH",
                "--outdir", str(out_dir), str(comp.root_path), str(job_path),
            ],
            capture_output=True, text=True, check=False,
        )
        assert run_res.returncode == 0, f"cwltool failed:\n{run_res.stdout}\n{run_res.stderr}"
        out_t = types.RecordT(
            {"files": types.ListT(types.FileT()), "notes": types.ListT(types.STRING),
             "copies": types.ListT(types.opt_t(types.FileT()))}
        )
        assert dynamics.observable_equiv(decode_cwl(json.loads(run_res.stdout), out_t), ora.value)


@pytest.mark.fast
def test_codetask_and_at_task_refusals() -> None:
    """`@task` rejects bare `Path`, local closures, bare `__main__`, and unsupported `CodeTask` forms."""
    def _local(x: int) -> int:
        return x

    with pytest.raises(diagnostics.SophiosError) as exc_local:
        task(_local)
    assert exc_local.value.diagnostic.code is diagnostics.Code.E102

    def _bare_path(p: Path) -> str:
        return p.name

    _bare_path.__qualname__ = "_bare_path"
    with pytest.raises(diagnostics.SophiosError) as exc_path:
        task(_bare_path)
    assert exc_path.value.diagnostic.code is diagnostics.Code.E102

    def _main_fn(x: int) -> int:
        return x

    _main_fn.__qualname__ = "_main_fn"
    _main_fn.__module__ = "__main__"
    with pytest.raises(diagnostics.SophiosError) as exc_main:
        task(_main_fn)
    assert exc_main.value.diagnostic.code is diagnostics.Code.E102

    # `.wic` `python:` tool forbids `env:` and explicit output captures.
    for bad_wic in (
        "tool: p1\npython: os.path.join\nenv: { A: b }\n",
        "tool: p2\npython: os.path.join\noutputs: { x: String = read(stdout) }\n",
    ):
        _, bdiags = wic.from_wic(bad_wic)
        assert any(d.code is diagnostics.Code.E102 for d in bdiags)

    # Path nested inside Record on a CodeTask is refused at Stage 3 with E302.
    nested = abt.CodeTask(
        "nested_f", "python", "pkg.mod.fn",
        (abt.PortDecl("r", types.RecordT({"f": types.FileT()})),), (),
    )
    bad_wf = abt.Workflow(
        "bad_ct", (abt.PortDecl("r", types.RecordT({"f": types.FileT()})),),
        (abt.Binding("s", abt.CallExpr(nested, (("r", abt.Var("r")),)), abt.StepMeta("s")),), (),
    )
    for bd in (CwlBackdoor(), NextflowBackdoor()):
        rep = bd.compile(bad_wf)
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E302


@pytest.mark.fast
def test_subworkflow_tolerate_short_circuits_and_compiles(tmp_path: Path) -> None:
    """`tolerate` on a sub-workflow lowers to Option-monad short-circuiting across Oracle, CWL, and Nextflow."""
    t1_in = Inputs(x=T.String)
    t1 = Tool(
        "s1", inputs=t1_in, outputs=Outputs(a=read("a.txt")),
        script='[ "$1" = "fail1" ] && exit 2; printf "%s" "A:$1" > a.txt\n', args=[t1_in.x],
    )
    t2_in = Inputs(a=T.String)
    t2 = Tool(
        "s2", inputs=t2_in, outputs=Outputs(b=read("b.txt")),
        script='[ "$1" = "A:fail2" ] && exit 3; printf "%s" "B:$1" > b.txt\n', args=[t2_in.a],
    )
    p_in = Inputs(x=T.String)
    s1 = Step(t1).bind(p_in)
    s2 = Step(t2).bind(a=s1)
    sub_wf = Workflow("prep", inputs=p_in, steps=[s1, s2], outputs=Outputs(a=s1, b=s2))

    wf_in = Inputs(xs=T.List(T.String))
    pairs = Step(sub_wf, tolerate="1-125").each(x=wf_in.xs)
    kept = Step.drop_nulls("kept", pairs)
    wf = Workflow("top", inputs=wf_in, steps=[pairs, kept], outputs=Outputs(a=kept.a, b=kept.b)).to_kernel()

    lowered = lower_tolerate_workflows(wf)
    assert statics.check_workflow(lowered).ok
    run_in = {"xs": abt.ListVal((abt.StringVal("ok"), abt.StringVal("fail1"), abt.StringVal("fail2")))}
    ora_orig = dynamics.evaluate_workflow(wf, run_in, LocalOracleExec(tmp_path / "orig"))
    ora_low = dynamics.evaluate_workflow(lowered, run_in, LocalOracleExec(tmp_path / "low"))
    expected = abt.RecordVal(
        (("a", abt.ListVal((abt.StringVal("A:ok"),))), ("b", abt.ListVal((abt.StringVal("B:A:ok"),))))
    )
    assert isinstance(ora_orig, dynamics.Ok) and ora_orig.value == expected
    assert isinstance(ora_low, dynamics.Ok) and ora_low.value == expected

    cwl_rep = CwlBackdoor().compile(wf)
    nf_rep = NextflowBackdoor().compile(wf)
    assert isinstance(cwl_rep, Lowered) and isinstance(nf_rep, Lowered)
    if HAS_CWLTOOL:
        assert_one_way_conformance(CWL_ADAPTER, wf, run_in, tmp_path / "cwl_subtol")

    # Inner un-tolerated scatter or narrower inner tolerate inside a tolerated sub-workflow is refused (E303).
    sc_in = Inputs(xs=T.List(T.String))
    bad_sc = Workflow("bad_sc", inputs=sc_in, steps=[Step(t1).each(x=sc_in.xs)])
    bad_top = Workflow("bt", inputs=sc_in, steps=[Step(bad_sc, tolerate="1-125").bind(sc_in)]).to_kernel()
    for bd in (CwlBackdoor(), NextflowBackdoor()):
        rep = bd.compile(bad_top)
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303
