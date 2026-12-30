"""End-to-end tests for `StageData`, `.wic` `python:` `CodeTask`, `lower_code_task`, and `@task`."""
from dataclasses import dataclass
import enum
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from typing import Annotated

import pytest

from core.helpers import run_cli
from properties.doors.harness import (
    CWL_ADAPTER,
    HAS_CWLTOOL,
    LocalOracleExec,
    assert_one_way_conformance,
    dir_val,
    validate_cwl,
)
from properties.doors.test_nextflow_door import NEXTFLOW_ADAPTER, _HAS_NEXTFLOW
from sophios import diagnostics, driver, runners
from sophios.api.python import Inputs, Needs, Outputs, StageData, Step, Tool, Workflow, read, task
from sophios.api.python import types as T
from sophios.doors.cwl import CwlBackdoor
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused, lower_tolerate_workflows
from sophios.kernel import abt, dynamics, statics, types
from sophios.runtime import _bundle as rt_bundle, local as rt_local
from sophios.runtime.status import WorkflowRunError
from sophios.surface import lift, wic


class _Mode(enum.Enum):
    Fast = "fast"
    Slow = "slow"


class _WfMode(T.Enum):
    Fast = T.symbol()
    Slow = T.symbol()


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
    mode: _Mode | None = _Mode.Fast,
    modes: list[_Mode] = [_Mode.Fast],  # noqa: B006
    extra: dict[str, int] | None = None,
) -> _ProcOut:
    assert type(cfg.scale) is float
    out_path = Path(f"{sample.name}.out.txt")
    extra_sum = sum(extra.values()) if extra else 0
    mname = mode.name if mode is not None else "None"
    out_path.write_text(
        f"{sample.name}:{mname}:{len(modes)}:{cfg.scale!r}:{','.join(cfg.tags)}:{extra_sum}",
        encoding="utf-8",
    )
    opt_path: Path | None = None
    if mode is _Mode.Slow:
        opt_path = Path(f"{sample.name}.copy.txt")
        opt_path.write_text("copy", encoding="utf-8")
    return _ProcOut(out_file=out_path, note=f"ok:{sample.name}", opt_copy=opt_path)


@dataclass
class _EdgeOut:
    sig: str
    files: list[Annotated[Path, T.File]]
    link: Annotated[Path, T.File]


@task
def _edge_paths(text: str, whole: float) -> _EdgeOut:
    assert type(whole) is float
    zf = Path("z.txt")
    af = Path("a.txt")
    zf.write_text("z", encoding="utf-8")
    af.write_text("a", encoding="utf-8")
    target = Path("v1.txt")
    target.write_text("v1", encoding="utf-8")
    link = Path("latest.txt")
    try:
        link.symlink_to(target)
    except OSError:
        link.write_text("v1", encoding="utf-8")
    return _EdgeOut(sig=f"{len(text)}:{whole!r}", files=[zf, af], link=link)


@task
def _touch_none(msg: str) -> None:
    assert msg


@task
def _echo_file(f: Annotated[Path, T.File]) -> Annotated[Path, T.File]:
    return f


@task(secrets=["API_TOKEN"])
def _read_secret(tag: str) -> str:
    return f"{tag}:{len(os.environ['API_TOKEN'])}"


def _secrets_workflow() -> Workflow:
    """Sub-workflow + scatter calling `@task(secrets=...)` and `Tool(script=..., secrets=...)`."""
    sub_in = Inputs(tags=T.List(T.String))
    sc = Step("sc", _read_secret).each(tag=sub_in.tags)
    sub = Workflow("sec_sub", inputs=sub_in, steps=[sc], outputs=Outputs(tags=sc))

    check_tool = Tool(
        "sec_script",
        outputs=Outputs(sig=read("sig.txt")),
        interp="python3",
        labels=["high-mem", "gpu"],
        secrets=["API_TOKEN", "DB_PASS"],
        script=(
            "import os; from pathlib import Path\n"
            "Path('sig.txt').write_text(f\"{len(os.environ['API_TOKEN'])}:{len(os.environ['DB_PASS'])}\", encoding='utf-8')\n"
        ),
    )
    wf_in = Inputs(tags=T.List(T.String))
    s_sub = Step("s_sub", sub).bind(tags=wf_in.tags)
    s_scr = Step("s_scr", check_tool)
    return Workflow("sec_wf", inputs=wf_in, steps=[s_sub, s_scr], outputs=Outputs(tags=s_sub.tags, sig=s_scr.sig))


def _assert_no_secret_leak(root: Path, *needles: str) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="ignore")
            for needle in needles:
                assert needle not in text, f"Secret leaked into {path}"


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
        interp="python3",
        script=(
            "import shutil\n"
            "for n in ('msg.txt', 'cfg.json', 'w.json', 'opt.json', 'sh.json'):\n"
            "    shutil.copyfile(f'in_{n}', f'out_{n}')\n"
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
    """`@task` runs via default local runner, preserves float/CRLF/order/symlink names, and rejects dotfiles."""
    assert _touch_none("ok") is None
    assert isinstance(_list_subdirs, Tool) and isinstance(_list_subdirs.to_kernel(), abt.CodeTask)

    reloaded, rdiags = wic.from_wic(_process_dir.write())
    assert not rdiags and reloaded == _process_dir.to_kernel()

    wf_in = Inputs(
        root=T.Dir,
        in_file=T.File,
        cfg=T.Record(scale=T.Float, tags=T.List(T.String)),
        mode=_WfMode,
        extra=T.Opt(T.Map(T.Int)),
        text=T.String,
        whole=T.Float,
    )
    dirs = Step("dirs", _list_subdirs).bind(root=wf_in.root)
    proc = Step("proc", _process_dir).each(sample=dirs).bind(cfg=wf_in.cfg, mode=wf_in.mode, extra=wf_in.extra)
    edge = Step("edge", _edge_paths).bind(text=wf_in.text, whole=wf_in.whole)
    echo = Step("echo", _echo_file).bind(f=wf_in.in_file)
    done = Step("done", _touch_none).bind(msg="hi")
    wf_out = Outputs(
        files=proc.out_file,
        notes=proc.note,
        copies=proc.opt_copy,
        sig=edge.sig,
        ordered=edge.files,
        link=edge.link,
        echo=echo,
    )
    wf_obj = Workflow("py_wf", inputs=wf_in, steps=[dirs, proc, edge, echo, done], outputs=wf_out)
    wf = wf_obj.to_kernel()
    lifted, ldiags = lift.to_wic_doc(wf)
    assert lifted is not None and not ldiags
    assert abt.alpha_equiv(wf, Workflow.load(text=wic.write_wic(lifted)).to_kernel())

    root_dir = tmp_path / "cohort"
    (root_dir / "PAT_001").mkdir(parents=True)
    (root_dir / "PAT_002").mkdir(parents=True)
    (root_dir / "PAT_001" / "slice.dcm").write_text("d1", encoding="utf-8")
    (root_dir / "PAT_002" / "slice.dcm").write_text("d2", encoding="utf-8")
    orig_file = tmp_path / "orig.txt"
    orig_file.write_text("orig", encoding="utf-8")
    args: dict[str, abt.Val] = {
        "root": dir_val(root_dir),
        "in_file": abt.FileVal(str(orig_file), orig_file.name),
        "cfg": abt.RecordVal({"scale": abt.FloatVal(2.0), "tags": abt.ListVal((abt.StringVal("t1"),))}),
        "mode": abt.InjVal("Fast", abt.UNIT_VAL),
        "extra": abt.InjVal("Some", abt.MapVal({"a": abt.IntVal(4)})),
        "text": abt.StringVal("a\r\nb"),
        "whole": abt.FloatVal(2.0),
    }
    tests_dir = str(Path(__file__).resolve().parents[2])
    src_dir = str(Path(__file__).resolve().parents[3] / "src")
    ora_py = os.pathsep.join([src_dir, tests_dir, *(p for p in [os.environ.get("PYTHONPATH", "")] if p)])
    with monkeypatch.context() as mp:
        mp.setenv("PYTHONPATH", ora_py)
        ora = dynamics.evaluate_workflow(wf, args, LocalOracleExec(tmp_path / "ora"))
    assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
    assert ora.value.fields["notes"] == abt.ListVal((abt.StringVal("ok:PAT_001"), abt.StringVal("ok:PAT_002")))
    assert ora.value.fields["sig"] == abt.StringVal("4:2.0")
    ordered_v = ora.value.fields["ordered"]
    assert isinstance(ordered_v, abt.ListVal)
    assert [f.basename for f in ordered_v.items if isinstance(f, abt.FileVal)] == ["z.txt", "a.txt"]
    link_v = ora.value.fields["link"]
    assert isinstance(link_v, abt.FileVal) and link_v.basename == "latest.txt"
    files_v = ora.value.fields["files"]
    assert isinstance(files_v, abt.ListVal) and len(files_v.items) == 2
    file_items = [f for f in files_v.items if isinstance(f, abt.FileVal)]
    assert [f.basename for f in file_items] == ["PAT_001.out.txt", "PAT_002.out.txt"]
    assert Path(file_items[0].loc).read_text(encoding="utf-8") == "PAT_001:Fast:1:2.0:t1:4"
    assert ora.value.fields["copies"] == abt.ListVal(
        (abt.InjVal("Null", abt.UNIT_VAL), abt.InjVal("Null", abt.UNIT_VAL))
    )

    assert isinstance(NextflowBackdoor().compile(wf), Lowered)
    for spec, exp_codes, nf_needle in (
        ("1-125", 126, "-ge 1"),
        ("any", 256, '-ne 0 ]; then printf'),
    ):
        tol_step = Step("proc_tol", _process_dir, tolerate=spec).each(sample=dirs).bind(
            cfg=_Cfg(scale=2.0, tags=["t1"]), mode=_Mode.Slow, extra=wf_in.extra,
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
        cwl_inputs = Inputs.of(
            root=root_dir,
            in_file=orig_file,
            cfg=_Cfg(scale=2.0, tags=["t1"]),
            mode=_Mode.Fast,
            extra={"a": 4},
            text="a\r\nb",
            whole=2.0,
        )
        res = wf_obj.run(
            inputs=cwl_inputs,
            runner=runners.Cwltool(),
            config=runners.RunConfig(str(tmp_path / "cwl_out")),
            basepath=tmp_path / "cwl_build",
        )
        assert res.exit_code == 0 and res.outputs is not None
        assert res.outputs["sig"] == "4:2.0"
        assert [Path(f["path"]).name for f in res.outputs["ordered"]] == ["z.txt", "a.txt"]
        assert Path(res.outputs["link"]["path"]).name == "latest.txt"
        assert res.outputs["notes"] == ["ok:PAT_001", "ok:PAT_002"]
        echo_out = Path(res.outputs["echo"]["path"])
        assert os.stat(echo_out).st_ino != os.stat(orig_file).st_ino
        with echo_out.open("a", encoding="utf-8") as fh:
            fh.write("CHANGED")
        assert orig_file.read_text(encoding="utf-8") == "orig"


@pytest.mark.fast
def test_codetask_and_at_task_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`@task` rejects bare `Path`, closures, `__main__`, unions, positional-only, `async def`, and missing modules."""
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

    def _union_fn(x: int | str) -> int:
        return 1

    _union_fn.__qualname__ = "_union_fn"
    with pytest.raises(diagnostics.SophiosError) as exc_union:
        task(_union_fn)
    assert exc_union.value.diagnostic.code is diagnostics.Code.E102

    def _pos_only(x: int, /) -> int:
        return x

    _pos_only.__qualname__ = "_pos_only"
    with pytest.raises(diagnostics.SophiosError) as exc_pos:
        task(_pos_only)
    assert exc_pos.value.diagnostic.code is diagnostics.Code.E102

    async def _async_fn(x: int) -> int:
        return x

    _async_fn.__qualname__ = "_async_fn"
    with pytest.raises(diagnostics.SophiosError) as exc_async:
        task(_async_fn)
    assert exc_async.value.diagnostic.code is diagnostics.Code.E102

    # `.wic` `python:` tool and `Tool(..., python=...)` forbid `env:`, output captures, and invalid callable paths.
    for bad_wic in (
        "tool: p1\npython: os.path.join\nenv: { A: b }\n",
        "tool: p2\npython: os.path.join\noutputs: { x: String = read(stdout) }\n",
        "tool: p3\npython: __main__.fn\noutputs: { x: Int }\n",
        "tool: p4\npython: bare\noutputs: { x: Int }\n",
    ):
        _, bdiags = wic.from_wic(bad_wic)
        assert any(d.code is diagnostics.Code.E102 for d in bdiags)
    for bad_py_tool in (
        lambda: Tool("p1", python="os.path.join", env={"A": "b"}),
        lambda: Tool("p2", python="os.path.join", outputs=Outputs(x=read("a.txt"))),
        lambda: Tool("p3", python="__main__.fn", outputs=Outputs(x=T.Int)),
        lambda: Tool("p4", python="os.path.join", command=["echo"]),
    ):
        with pytest.raises(diagnostics.SophiosError) as exc_pt:
            bad_py_tool()
        assert exc_pt.value.diagnostic.code is diagnostics.Code.E102

    # Task secrets: bare string, bad identifier, env collision, and `.wic` round-trip.
    with pytest.raises(TypeError):
        Tool("bad_sec_str", command=["true"], secrets="API_TOKEN")
    with pytest.raises(diagnostics.SophiosError) as exc_sec_bad:
        Tool("bad_sec_id", command=["true"], secrets=["bad-name"])
    assert exc_sec_bad.value.diagnostic.code is diagnostics.Code.E102
    _, sec_wic_diags = wic.from_wic("tool: bad_sec_w\nsecrets: [bad-name]\ncommand: true\n")
    assert any(d.code is diagnostics.Code.E102 for d in sec_wic_diags)
    with pytest.raises(diagnostics.SophiosError) as exc_sec_dup:
        Tool("bad_sec_dup", command=["true"], env={"API_TOKEN": "x"}, secrets=["API_TOKEN"])
    assert exc_sec_dup.value.diagnostic.code is diagnostics.Code.E202
    assert any(
        isinstance(e, statics.TypeMismatch)
        for e in statics.check_task(
            abt.ExecTask("k_sec", (), (), abt.Command(abt.LitWord("true")), secrets=frozenset({"9BAD"}))
        )
    )
    for sec_tool in (_read_secret, Tool("sec_sh", command=["true"], secrets=["API_TOKEN", "DB_PASS"])):
        rt_sec, rt_diags = wic.from_wic(sec_tool.write())
        assert not rt_diags and rt_sec == sec_tool.to_kernel()

    # Kernel statics stays language-neutral (non-python runtime is valid; blank runtime/fn_ref fail);
    # invalid Python fn_ref on direct CodeTask is refused at Stage 3 / lift with E302.
    assert statics.check_task(abt.CodeTask("rfn", "r", "pkg.fn", (), (abt.OutputDecl("y", types.INT),))) == ()
    assert statics.check_task(abt.CodeTask("blank_rt", " ", "pkg.fn", (), ()))
    assert statics.check_task(abt.CodeTask("blank_fn", "python", " ", (), ()))
    bad_ref_ct = abt.CodeTask("bad_py", "python", "__main__.fn", (), ())
    _, ldiags = lift.to_wic_doc(bad_ref_ct)
    assert any(d.code is diagnostics.Code.E302 for d in ldiags)

    # Path nested inside Record, tagged Sum, or invalid Python callable on a CodeTask is refused at Stage 3 with E302.
    union_port = abt.PortDecl("x", types.SumT({"Int": types.INT, "String": types.STRING}))
    for bad_task in (
        abt.CodeTask("nested_f", "python", "pkg.mod.fn", (abt.PortDecl("r", types.RecordT({"f": types.FileT()})),), ()),
        abt.CodeTask("union_ct", "python", "pkg.mod.fn", (union_port,), ()),
        bad_ref_ct,
    ):
        port_args = tuple((p.name, abt.Var(p.name)) for p in bad_task.inputs)
        bad_wf = abt.Workflow(
            "bad_ct", bad_task.inputs,
            (abt.Binding("s", abt.CallExpr(bad_task, port_args), abt.StepMeta("s")),), (),
        )
        for bd in (CwlBackdoor(), NextflowBackdoor()):
            rep = bd.compile(bad_wf)
            assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E302

    # Missing host-native module is caught in local preflight with E401 (both Python API and CLI);
    # import-hook dotted package is accepted without polluting runner env.
    missing_wic = "tool: miss\npython: no_such_mod_xyz.fn\ninputs: { x: Int }\noutputs: { result: Int }\n"
    missing_tool = Tool.load(text=missing_wic)
    miss_wf = Workflow("miss_wf", steps=[Step("m", missing_tool).bind(x=1)])
    miss_diags = miss_wf.check(runner=runners.Cwltool(), basepath=tmp_path / "chk")
    assert any(d.code is diagnostics.Code.E401 for d in miss_diags)

    (tmp_path / "miss_t.wic").write_text(
        "tool: miss\npython: no_such_mod_cli.fn\noutputs: { r: Int }\n",
        encoding="utf-8",
    )
    miss_wf_file = tmp_path / "miss_cli.wic"
    miss_wf_file.write_text(
        "workflow: miss_cli\nsteps:\n  m:\n    run: miss_t.wic\n    out: !& m\noutputs: { r: !* m.r }\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    assert run_cli(monkeypatch, "check", miss_wf_file) == 1
    assert "E401" in capsys.readouterr().err

    lib_dirs = rt_bundle._sysconfig_lib_dirs()
    assert not rt_bundle._is_lib_dir(Path(sys.prefix) / "scripts", lib_dirs)
    purelib = sysconfig.get_path("purelib")
    assert purelib and rt_bundle._is_lib_dir(Path(purelib), lib_dirs)

    hook_root = tmp_path / "hook_src"
    (hook_root / "flatpkg" / "sub").mkdir(parents=True)
    (hook_root / "flatpkg" / "__init__.py").write_text("", encoding="utf-8")
    (hook_root / "flatpkg" / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (hook_root / "flatpkg" / "sub" / "tasks.py").write_text("def hi() -> int:\n    return 2\n", encoding="utf-8")

    class _FlatFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):  # type: ignore[no-untyped-def]
            if fullname == "flatpkg" or fullname.startswith("flatpkg."):
                return importlib.machinery.PathFinder.find_spec(fullname, [str(hook_root)])
            return None

    finder = _FlatFinder()
    sys.meta_path.insert(0, finder)
    try:
        hook_tool = Tool.load(text="tool: hi\npython: flatpkg.sub.tasks.hi\noutputs: { result: Int }\n")
        hook_wf = Workflow("hook_wf", steps=[Step("h", hook_tool)])
        hook_diags = hook_wf.check(runner=runners.Cwltool(), basepath=tmp_path / "hchk")
        assert not [d for d in hook_diags if d.code is diagnostics.Code.E401]
        if HAS_CWLTOOL:
            hook_req = rt_local.prepare_request(
                hook_wf.to_kernel(), runner=runners.Cwltool(), basepath=tmp_path / "hchk", check=True
            )
            assert hook_req.env == {}
            hres = hook_wf.run(
                runner=runners.Cwltool(),
                config=runners.RunConfig(str(tmp_path / "hout")),
                basepath=tmp_path / "hbuild",
            )
            assert hres.exit_code == 0 and hres.outputs == {"result": 2}
        bad_sub = Tool.load(text="tool: bad\npython: flatpkg.sub.nope.hi\noutputs: { result: Int }\n")
        bad_hook_diags = Workflow("bh", steps=[Step("b", bad_sub)]).check(
            runner=runners.Cwltool(), basepath=tmp_path / "bchk"
        )
        assert any(d.code is diagnostics.Code.E401 for d in bad_hook_diags)
    finally:
        sys.meta_path.remove(finder)
        for mod_k in [k for k in sys.modules if k == "flatpkg" or k.startswith("flatpkg.")]:
            sys.modules.pop(mod_k, None)

    class _OtherMode(enum.Enum):
        Fast = 1
        Other = 2

    with pytest.raises(diagnostics.SophiosError) as exc_enum:
        Step("bad_e", _process_dir).bind(mode=_OtherMode.Fast)
    assert exc_enum.value.diagnostic.code is diagnostics.Code.E203


@pytest.mark.fast
def test_subworkflow_tolerate_short_circuits_and_compiles(tmp_path: Path) -> None:
    """`tolerate` on a sub-workflow lowers to Option-monad short-circuiting across Oracle, CWL, and Nextflow."""
    t1_in = Inputs(x=T.String)
    t1 = Tool(
        "s1",
        inputs=t1_in,
        outputs=Outputs(a=read("a.txt")),
        interp="python3",
        script=(
            "from pathlib import Path; import sys\n"
            "if sys.argv[1] == 'fail1': sys.exit(2)\n"
            "Path('a.txt').write_text(f'A:{sys.argv[1]}', encoding='utf-8', newline='\\n')\n"
        ),
        args=[t1_in.x],
    )
    t2_in = Inputs(a=T.String)
    t2 = Tool(
        "s2",
        inputs=t2_in,
        outputs=Outputs(b=read("b.txt")),
        interp="python3",
        script=(
            "from pathlib import Path; import sys\n"
            "if sys.argv[1] == 'A:fail2': sys.exit(3)\n"
            "Path('b.txt').write_text(f'B:{sys.argv[1]}', encoding='utf-8', newline='\\n')\n"
        ),
        args=[t2_in.a],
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

    # Inner un-tolerated scatter is refused on both doors (E303); 0-output tool in tolerated sub-wf is refused on CWL (E303).
    sc_in = Inputs(xs=T.List(T.String))
    bad_sc = Workflow("bad_sc", inputs=sc_in, steps=[Step(t1).each(x=sc_in.xs)])
    bad_top = Workflow("bt", inputs=sc_in, steps=[Step(bad_sc, tolerate="1-125").bind(sc_in)]).to_kernel()
    for bd in (CwlBackdoor(), NextflowBackdoor()):
        rep = bd.compile(bad_top)
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303

    z_out = Step("s", t1).bind(x="ok")
    zero_sub = Workflow("zsub", steps=[Step("z", _touch_none).bind(msg="hi"), z_out], outputs=Outputs(a=z_out))
    zero_top = Workflow("ztop", steps=[Step("zt", zero_sub, tolerate="1-125")], outputs=Outputs()).to_kernel()
    z_cwl = CwlBackdoor().compile(zero_top)
    assert isinstance(z_cwl, Refused) and z_cwl.diagnostics[0].code is diagnostics.Code.E303
    assert isinstance(NextflowBackdoor().compile(zero_top), Lowered)


def _keep_going_workflow(bad_log: Path, after_marker: Path) -> Workflow:
    bad = Tool(
        "bad",
        outputs=Outputs(ok=read("ok.txt")),
        interp="python3",
        script=(
            f"from pathlib import Path; import sys\n"
            f"with Path({str(bad_log)!r}).open('a', encoding='utf-8') as f: f.write('x\\n')\n"
            f"sys.exit(1)\n"
        ),
    )
    slow = Tool(
        "slow",
        outputs=Outputs(ok=read("s.txt")),
        interp="python3",
        script="from pathlib import Path; import time; time.sleep(0.8); Path('s.txt').write_text('ok', encoding='utf-8')\n",
    )
    after_slow = Tool(
        "after_slow",
        inputs=Inputs(s=T.String),
        outputs=Outputs(done=read("d.txt")),
        interp="python3",
        script=(
            f"from pathlib import Path\n"
            f"Path({str(after_marker)!r}).write_text('ran', encoding='utf-8')\n"
            f"Path('d.txt').write_text('ran', encoding='utf-8')\n"
        ),
    )
    s_slow = Step("slow", slow)
    return Workflow(
        "kg_wf",
        steps=[Step("bad", bad), s_slow, Step("after_slow", after_slow).bind(s=s_slow)],
        outputs=Outputs(),
    )


@pytest.mark.fast
def test_keep_going_and_local_module_on_cwl_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--keep-going` runs independent steps on cwltool/Toil, and local `@task` modules run with default settings."""
    if not HAS_CWLTOOL:
        pytest.skip("cwltool required")
    # Local module (typed @task + sub-workflow @task + cwd/sys.path helper + symlinked module + unhinted .wic)
    # runs on cwltool & Toil even with a broken python3 first on PATH and stdlib decoys in cwd.
    decoy_cwd = tmp_path / "decoy_cwd"
    decoy_cwd.mkdir()
    helper_name = f"_helper_{tmp_path.name.replace('-', '_')}"
    (decoy_cwd / f"{helper_name}.py").write_text("TAG = 'hlp'\n", encoding="utf-8")
    mod_dir = tmp_path / "local_mod"
    mod_dir.mkdir()
    mod_name = f"_local_task_{tmp_path.name.replace('-', '_')}"
    (mod_dir / f"{mod_name}.py").write_text(
        "from sophios.api.python import task\n"
        "@task\n"
        "def bump(x: float) -> str:\n"
        f"    import calendar, {helper_name}\n"
        f"    return f'{{{helper_name}.TAG}}:{{calendar.MONDAY}}:{{type(x).__name__}}:{{x!r}}'\n"
        "def unhinted(x):\n"
        "    return f'{type(x).__name__}:{x!r}'\n",
        encoding="utf-8",
    )
    real_dir = tmp_path / "real_mod"
    real_dir.mkdir()
    link_dir = tmp_path / "link_mod"
    link_dir.mkdir()
    sym_name = f"_sym_task_{tmp_path.name.replace('-', '_')}"
    real_impl = real_dir / "impl_v1.py"
    real_impl.write_text(
        "from sophios.api.python import task\n@task\ndef tag(x: float) -> str:\n    return f'sym:{x!r}'\n",
        encoding="utf-8",
    )
    (link_dir / f"{sym_name}.py").symlink_to(real_impl)
    monkeypatch.syspath_prepend(str(mod_dir))
    mod = importlib.import_module(mod_name)
    with monkeypatch.context() as mp_sym:
        mp_sym.syspath_prepend(str(link_dir))
        sym_mod = importlib.import_module(sym_name)
    raw_tool = Tool(
        "raw_bump",
        inputs=Inputs(x=T.Float),
        outputs=Outputs(result=T.String),
        python=f"{mod_name}.unhinted",
    )
    assert abt.alpha_equiv(
        Workflow("rt_py", steps=[Step("r", raw_tool)]).to_kernel(),
        Workflow.load(text=Workflow("rt_py", steps=[Step("r", raw_tool)]).write()).to_kernel(),
    )
    sub_in = Inputs(x=T.Float)
    sub_step = Step("sb", mod.bump).bind(x=sub_in.x)
    sub_wf = Workflow("loc_sub", inputs=sub_in, steps=[sub_step], outputs=Outputs(out=sub_step))
    wf_in = Inputs(x=T.Float)
    s_typed = Step("b", sub_wf).bind(x=wf_in.x)
    s_sym = Step("sym", sym_mod.tag).bind(x=wf_in.x)
    s_raw = Step("r", raw_tool).bind(x=wf_in.x)
    local_wf = Workflow(
        "loc_wf",
        inputs=wf_in,
        steps=[s_typed, s_sym, s_raw],
        outputs=Outputs(typed=s_typed.out, sym=s_sym, raw=s_raw),
    )

    # Local Watch with a missing host-native @task fails preflight under both Python API and CLI (`local_host=True`).
    miss_obs = Tool.load(
        text="tool: mobs\npython: no_such_watch_mod_xyz.fn\ninputs: { f: File }\noutputs: { r: Int }\n"
    )
    with pytest.raises(diagnostics.SophiosError) as w_exc:
        rt_local.prepare_request(
            local_wf.to_kernel(),
            inputs={"x": 2.0},
            runner=runners.Cwltool(),
            config=runners.RunConfig(str(tmp_path / "w_out")).watch(runners.Watch(miss_obs, live={"f": "*.txt"})),
            basepath=tmp_path / "w_chk",
            check=True,
        )
    assert w_exc.value.diagnostic.code is diagnostics.Code.E401

    env_obs_dir = tmp_path / "env_obs"
    env_obs_dir.mkdir()
    (env_obs_dir / "env_obs_mod.py").write_text("def obs(f):\n    return 1\n", encoding="utf-8")
    env_obs = Tool.load(text="tool: eobs\npython: env_obs_mod.obs\ninputs: { f: File }\noutputs: { r: Int }\n")
    rt_local.prepare_request(
        local_wf.to_kernel(),
        inputs={"x": 2.0},
        runner=runners.Cwltool(),
        config=runners.RunConfig(str(tmp_path / "w_out")).watch(runners.Watch(env_obs, live={"f": "*.txt"})),
        basepath=tmp_path / "w_chk",
        check=True,
        env={"PYTHONPATH": str(env_obs_dir)},
    )

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python3"
    fake_py.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_py.chmod(0o755)
    local_runners: list[tuple[str, runners.Runner]] = [("cwltool", runners.Cwltool())]
    if shutil.which("toil-cwl-runner"):
        local_runners.append(("toil", runners.Toil()))
    (decoy_cwd / "calendar.py").write_text("raise RuntimeError('shadowed calendar')\n", encoding="utf-8")
    (decoy_cwd / "random.py").write_text("raise RuntimeError('shadowed random')\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.chdir(decoy_cwd)
        mp.syspath_prepend(str(decoy_cwd))
        mp.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        for rname, runner in local_runners:
            res = local_wf.run(
                inputs=Inputs.of(x=2.0),
                runner=runner,
                config=runners.RunConfig(str(tmp_path / f"loc_{rname}_out")),
                basepath=tmp_path / f"loc_{rname}_build",
            )
            assert res.exit_code == 0 and res.outputs == {
                "typed": "hlp:0:float:2.0",
                "sym": "sym:2.0",
                "raw": "float:2.0",
            }

        # CLI `sophios check` / `sophios run` with sibling `side.py` works even with stdlib decoys in cwd,
        # while `sophios compile` stays portable (`python3`, no host paths).
        cli_dir = tmp_path / "cli_proj"
        cli_dir.mkdir()
        (cli_dir / "calendar.py").write_text("raise RuntimeError('shadowed calendar')\n", encoding="utf-8")
        (cli_dir / "side.py").write_text("import calendar\ndef f() -> int:\n    return 7\n", encoding="utf-8")
        (cli_dir / "t.wic").write_text("tool: t\npython: side.f\noutputs: { r: Int }\n", encoding="utf-8")
        cli_wic = cli_dir / "w.wic"
        cli_wic.write_text(
            "workflow: w\nsteps:\n  s:\n    run: t.wic\n    out: !& s\noutputs: { r: !* s.r }\n",
            encoding="utf-8",
        )
        assert (run_cli(monkeypatch, "check", cli_wic) or 0) == 0
        miss_obs_t = cli_dir / "miss_obs.wic"
        miss_obs_t.write_text("tool: mobs\npython: no_such_cli_watch.fn\ninputs: { f: File }\n", encoding="utf-8")
        miss_watch_yml = cli_dir / "miss.watch.yml"
        miss_watch_yml.write_text(f"observer: {miss_obs_t}\nlive: {{ f: '*.txt' }}\n", encoding="utf-8")
        capsys.readouterr()
        assert run_cli(monkeypatch, "check", cli_wic, "--watch", miss_watch_yml) == 1
        assert "E401" in capsys.readouterr().err
        for rname, runner in local_runners:
            cli_base = tmp_path / f"cli_{rname}_base"
            assert (
                run_cli(
                    monkeypatch, "run", cli_wic, "--runner", runner.name,
                    "--basepath", cli_base, "--outdir", tmp_path / f"cli_{rname}_out",
                )
                or 0
            ) == 0
            assert '"r": 7' in (cli_base / "output_w.json").read_text(encoding="utf-8")
        port_out = tmp_path / "port_compile"
        assert (run_cli(monkeypatch, "compile", cli_wic, "-o", port_out) or 0) == 0
        compiled_cwl = "\n".join(p.read_text(encoding="utf-8") for p in port_out.glob("*.cwl"))
        assert "python3" in compiled_cwl and str(cli_dir) not in compiled_cwl and sys.executable not in compiled_cwl

    # Tolerated sub-workflow summary uses real `sub~step` names on cwltool.
    fail_t = Tool(
        "ft", inputs=Inputs(x=T.String), outputs=Outputs(a=read("a.txt")),
        interp="python3", script="import sys; sys.exit(2)\n",
    )
    sub_in = Inputs(x=T.String)
    sub = Workflow("sub", inputs=sub_in, steps=[Step("a", fail_t).bind(sub_in)])
    twf = Workflow("twf", steps=[Step("p1", sub, tolerate=[2]).bind(x="hi")], outputs=Outputs())
    capsys.readouterr()
    twf.run(
        runner=runners.Cwltool(),
        config=runners.RunConfig(str(tmp_path / "tol_out")),
        basepath=tmp_path / "tol_build",
    )
    assert "  - p1~a (exit 2)" in capsys.readouterr().err

    # --keep-going runs independent `slow -> after_slow` on cwltool (and Toil if installed).
    active_runners: list[tuple[str, runners.Runner]] = [("cwltool", runners.Cwltool(keep_going=True))]
    if shutil.which("toil-cwl-runner"):
        active_runners.append(("toil", runners.Toil(keep_going=True)))
    for rname, runner in active_runners:
        bad_log = tmp_path / f"{rname}_bad.log"
        after_marker = tmp_path / f"{rname}_after.txt"
        kg_wf = _keep_going_workflow(bad_log, after_marker)
        with pytest.raises(WorkflowRunError):
            kg_wf.run(
                runner=runner,
                config=runners.RunConfig(str(tmp_path / f"{rname}_out")),
                basepath=tmp_path / f"{rname}_build",
            )
        assert after_marker.is_file(), f"{rname} did not run independent step after_slow"

    # Task secrets: preflight E401 when unset, zero-leak run.sh execution, and real cwltool (+ provenance) / Toil runs.
    sec_wf = _secrets_workflow()
    tok_val, pass_val = "SECRET_TOK_99887766", "SECRET_PASS_554433"
    with monkeypatch.context() as mp:
        mp.delenv("API_TOKEN", raising=False)
        mp.delenv("DB_PASS", raising=False)
        sec_diags = sec_wf.check(inputs=Inputs.of(tags=["a"]), runner=runners.Cwltool(), basepath=tmp_path / "sec_chk")
        assert {d.code for d in sec_diags} == {diagnostics.Code.E401}
    sh_base = tmp_path / "sec_sh_base"
    watch_obs = Tool("w_obs", inputs=Inputs(f=T.File), outputs=Outputs(), command=["true"])
    sec_wf.run(
        inputs=Inputs.of(tags=["a", "bb"]),
        runner=runners.Cwltool(provenance=False),
        config=runners.RunConfig(str(tmp_path / "sec_sh_out")).watch(runners.Watch(watch_obs, live={"f": "*.txt"})),
        basepath=sh_base,
        env={"API_TOKEN": tok_val, "DB_PASS": pass_val},
        script_only=True,
    )
    run_sh = (sh_base / "run.sh").read_text(encoding="utf-8")
    assert " | " in run_sh and " - " not in run_sh and "mktemp" not in run_sh
    _assert_no_secret_leak(sh_base, tok_val, pass_val)
    clean_env = {k: v for k, v in os.environ.items() if k not in ("API_TOKEN", "DB_PASS")}
    sh_unset = subprocess.run(
        ["/bin/bash", str(sh_base / "run.sh")], env=clean_env, capture_output=True, text=True, check=False
    )
    assert sh_unset.returncode != 0
    sh_proc = subprocess.run(
        ["/bin/bash", str(sh_base / "run.sh")],
        env={**clean_env, "API_TOKEN": tok_val, "DB_PASS": pass_val},
        capture_output=True,
        text=True,
        check=False,
    )
    assert sh_proc.returncode == 0, sh_proc.stderr
    _assert_no_secret_leak(sh_base, tok_val, pass_val)

    sec_runners: list[tuple[str, runners.Runner]] = [("cwltool", runners.Cwltool(provenance=True))]
    if shutil.which("toil-cwl-runner"):
        sec_runners.append(("toil", runners.Toil(provenance=False)))
    for rname, runner in sec_runners:
        s_base = tmp_path / f"sec_{rname}_base"
        s_res = sec_wf.run(
            inputs=Inputs.of(tags=["x", "yy"]),
            runner=runner,
            config=runners.RunConfig(str(tmp_path / f"sec_{rname}_out")),
            basepath=s_base,
            env={"API_TOKEN": tok_val, "DB_PASS": pass_val},
        )
        assert s_res.exit_code == 0 and s_res.outputs == {"tags": ["x:19", "yy:19"], "sig": "19:18"}
        _assert_no_secret_leak(s_base, tok_val, pass_val)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
def test_codetask_stagedata_tolerate_and_keep_going_on_nextflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nextflow executes StageData, `@task` edge cases, tolerated sub-workflows, and `--keep-going` with retries."""
    # 1. StageData + @task (whole float, CRLF, list order, symlink name) on Nextflow even with broken python3 on PATH.
    wf_in = Inputs(text=T.String, whole=T.Float)
    edge = Step("edge", _edge_paths).bind(text=wf_in.text, whole=wf_in.whole)
    edge_wf = Workflow(
        "nf_edge", inputs=wf_in, steps=[edge], outputs=Outputs(sig=edge.sig, files=edge.files, link=edge.link)
    )
    fake_bin = tmp_path / "nf_fake_bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python3"
    fake_py.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_py.chmod(0o755)
    with monkeypatch.context() as mp:
        mp.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        res = edge_wf.run(
            inputs=Inputs.of(text="a\r\nb", whole=2.0),
            runner=runners.Nextflow(),
            config=runners.RunConfig(str(tmp_path / "nf_edge_out")),
            basepath=tmp_path / "nf_edge_build",
        )
    assert res.exit_code == 0 and res.outputs is not None
    assert res.outputs["sig"] == "4:2.0"
    assert [Path(f["path"]).name for f in res.outputs["files"]] == ["z.txt", "a.txt"]
    assert Path(res.outputs["link"]["path"]).name == "latest.txt"

    nf_cli_dir = tmp_path / "nf_cli_proj"
    nf_cli_dir.mkdir()
    (nf_cli_dir / "nf_side.py").write_text("def f() -> int:\n    return 9\n", encoding="utf-8")
    (nf_cli_dir / "nf_t.wic").write_text("tool: t\npython: nf_side.f\noutputs: { r: Int }\n", encoding="utf-8")
    nf_cli_wic = nf_cli_dir / "nf_w.wic"
    nf_cli_wic.write_text(
        "workflow: nf_w\nsteps:\n  s:\n    run: nf_t.wic\n    out: !& s\noutputs: { r: !* s.r }\n",
        encoding="utf-8",
    )
    nf_cli_base = tmp_path / "nf_cli_base"
    assert (
        run_cli(
            monkeypatch,
            "run",
            nf_cli_wic,
            "--target",
            "nextflow",
            "--basepath",
            nf_cli_base,
            "--outdir",
            tmp_path / "nf_cli_out",
        )
        or 0
    ) == 0
    assert '"r": 9' in (nf_cli_base / "output_nf_w.json").read_text(encoding="utf-8")

    # 2. Tolerated sub-workflow short-circuiting + real `sub~step` summary on Nextflow.
    t1_in = Inputs(x=T.String)
    t1 = Tool(
        "s1",
        inputs=t1_in,
        outputs=Outputs(a=read("a.txt")),
        interp="python3",
        script=(
            "from pathlib import Path; import sys\n"
            "if sys.argv[1] == 'fail1': sys.exit(2)\n"
            "Path('a.txt').write_text(f'A:{sys.argv[1]}', encoding='utf-8')\n"
        ),
        args=[t1_in.x],
    )
    p_in = Inputs(x=T.String)
    sub = Workflow("prep", inputs=p_in, steps=[Step("a", t1).bind(p_in)])
    twf_in = Inputs(xs=T.List(T.String))
    pairs = Step("p1", sub, tolerate="1-125").each(x=twf_in.xs)
    kept = Step.drop_nulls("kept", pairs)
    twf = Workflow("nf_subtol", inputs=twf_in, steps=[pairs, kept], outputs=Outputs(a=kept))
    assert_one_way_conformance(
        NEXTFLOW_ADAPTER,
        twf.to_kernel(),
        {"xs": abt.ListVal((abt.StringVal("ok"), abt.StringVal("fail1")))},
        tmp_path / "nf_subtol_conf",
    )
    capsys.readouterr()
    twf.run(
        inputs=Inputs.of(xs=["ok", "fail1"]),
        runner=runners.Nextflow(),
        config=runners.RunConfig(str(tmp_path / "nf_tol_out")),
        basepath=tmp_path / "nf_tol_build",
    )
    assert "  - p1~a (exit 2)" in capsys.readouterr().err

    # 3. --keep-going runs independent `slow -> after_slow` AND respects RunPolicy(retries=2).
    bad_log = tmp_path / "nf_bad.log"
    after_marker = tmp_path / "nf_after.txt"
    kg_wf = _keep_going_workflow(bad_log, after_marker)
    with pytest.raises(WorkflowRunError):
        kg_wf.run(
            runner=runners.Nextflow(keep_going=True),
            config=runners.RunConfig(str(tmp_path / "nf_kg_out")).policy(runners.RunPolicy(retries=2)),
            basepath=tmp_path / "nf_kg_build",
        )
    assert after_marker.is_file(), "Nextflow --keep-going did not run independent step after_slow"
    assert len(bad_log.read_text(encoding="utf-8").splitlines()) == 3

    # 4. Task secrets on Nextflow via throwaway NXF_HOME (incl. script_only zero-leak & hyphenated label skip).
    sec_wf = _secrets_workflow()
    tok_val, pass_val = "NF_SECRET_TOK_998877", "NF_SECRET_PASS_5544"
    nxf_home = tmp_path / "nxf_secret_home"
    nxf_home.mkdir()
    nf_env = {"NXF_HOME": str(nxf_home)}
    nf_sh_base = tmp_path / "nf_sec_sh_base"
    sec_wf.run(
        inputs=Inputs.of(tags=["x"]),
        runner=runners.Nextflow(),
        config=runners.RunConfig(str(tmp_path / "nf_sec_sh_out")),
        basepath=nf_sh_base,
        env={**nf_env, "API_TOKEN": tok_val, "DB_PASS": pass_val, "PLAIN_VAR": "kept"},
        script_only=True,
    )
    nf_run_sh = (nf_sh_base / "run.sh").read_text(encoding="utf-8")
    assert "export PLAIN_VAR=kept" in nf_run_sh and "export API_TOKEN=" not in nf_run_sh
    _assert_no_secret_leak(nf_sh_base, tok_val, pass_val)
    with pytest.raises(WorkflowRunError):
        sec_wf.run(
            inputs=Inputs.of(tags=["x"]),
            runner=runners.Nextflow(),
            config=runners.RunConfig(str(tmp_path / "nf_sec_fail_out")),
            basepath=tmp_path / "nf_sec_fail_base",
            env=nf_env,
        )
    full_nf_env = {**os.environ, **nf_env}
    subprocess.run(["nextflow", "secrets", "set", "API_TOKEN", tok_val], check=True, env=full_nf_env)
    subprocess.run(["nextflow", "secrets", "set", "DB_PASS", pass_val], check=True, env=full_nf_env)
    nf_sec_base = tmp_path / "nf_sec_base"
    nf_sec_res = sec_wf.run(
        inputs=Inputs.of(tags=["x", "yy"]),
        runner=runners.Nextflow(),
        config=runners.RunConfig(str(tmp_path / "nf_sec_out")),
        basepath=nf_sec_base,
        env=nf_env,
    )
    assert nf_sec_res.exit_code == 0 and nf_sec_res.outputs == {"tags": ["x:20", "yy:20"], "sig": "20:19"}
    assert any(d.code is diagnostics.Code.E303 and "high-mem" in d.message for d in nf_sec_res.diagnostics)
    _assert_no_secret_leak(nf_sec_base, tok_val, pass_val)
