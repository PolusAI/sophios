"""PR 3B-1 proof gates: Nextflow Hypothesis codec/totality laws, one-way soundness, service form, and corpus."""
from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from properties.kernel.gen import GeneratedWorkflow, st_mixed_members, st_type, st_typed_workflow, st_val
from sophios import diagnostics, driver
from sophios.doors.nextflow import (
    NF_MAX_SAFE_INT,
    NextflowBackdoor,
    NfIntOverflowError,
    ServiceBundle,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
)
from sophios.doors.nextflow.audit import find_service_output_folders
from sophios.doors.nextflow.codec import check_nf_service_type
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, dynamics, types
from .harness import (
    DOORS_FIXTURES,
    TargetAdapter,
    assert_codec_laws,
    assert_stage3_totality,
    checkouts_root,
    materialize_val,
)

FAST = budget(120)
_HAS_NEXTFLOW = sys.platform != "win32" and shutil.which("nextflow") is not None
_CHECKOUTS = checkouts_root()
_DOOR_FIX = DOORS_FIXTURES / "nextflow_door"
_CORPUS_WICS = (
    "image-workflows/workflows/bbbc.wic",
    "mm-workflows/workflows/docking/molgan.wic",
    "mm-workflows/workflows/docking/load_trained_molgan.wic",
)


def _corpus_search_dirs() -> list[Path]:
    candidates = (
        Path(__file__).resolve().parents[3] / "tests/core/data/cwl",
        _CHECKOUTS / "image-workflows/cwl_adapters",
        _CHECKOUTS / "mm-workflows/cwl_adapters",
    )
    return [d for d in candidates if d.is_dir()]


def _load_wic_wf(rel: str) -> abt.Workflow:
    p = _DOOR_FIX / rel
    wf = driver.load(p.name, base_dir=p.parent).to_kernel()
    assert isinstance(wf, abt.Workflow)
    return wf


def _run_nextflow(
    root_path: Path, _wf: abt.Workflow, job: Mapping[str, Any], run_dir: Path
) -> tuple[int, Mapping[str, Any] | None, str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    params_path = run_dir / "params.json"
    params_path.write_text(dumps_nextflow_params(job), encoding="utf-8")
    out_dir = run_dir / "out"
    proc = subprocess.run(
        [
            "nextflow", "run", str(root_path),
            "-params-file", str(params_path),
            "-output-dir", str(out_dir),
            "-w", str(run_dir / "work"),
        ],
        cwd=root_path.parent,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    logs = f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out_json = out_dir / "_sophios_outputs.json"
    if proc.returncode != 0 or not out_json.is_file():
        return (proc.returncode or 1), None, logs
    return 0, dict(json.loads(out_json.read_text(encoding="utf-8"))), logs


NEXTFLOW_ADAPTER = TargetAdapter(
    target="nextflow",
    backdoor=NextflowBackdoor(),
    max_safe_int=NF_MAX_SAFE_INT,
    overflow_exc=NfIntOverflowError,
    encode=encode_nextflow,
    decode=decode_nextflow,
    is_available=_HAS_NEXTFLOW,
    execute=_run_nextflow,
)


def _build_64bit_nested_opt_and_dir_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Load the 60-bit signed Long, `-0.0`, `Opt(Opt(Int))`, and writable `Dir` conformance fixture."""
    _ = tmp_dir
    inputs: dict[str, abt.Val] = {
        "big": abt.IntVal((1 << 60) + 7),
        "nz": abt.FloatVal(-0.0),
        "nested": abt.InjVal("Some", abt.InjVal("Null", abt.UNIT_VAL)),
        "target_dir": abt.DirVal("fresh.outDir"),
    }
    return _load_wic_wf("nf64/nf_64_wf.wic"), inputs


@pytest.mark.fast
@FAST
@given(data=st.data(), raw_str=st.text())
def test_nextflow_codec_roundtrip_injectivity_and_params_escape(data: st.DataObject, raw_str: str) -> None:
    """Every Kernel type round-trips losslessly; a Dyn value whose members differ at any depth round-trips or
    is refused; service-injective types and `$`-escaped params round-trip."""
    typ = data.draw(st_type(max_depth=2))
    v1 = data.draw(st_val(typ))
    v2 = data.draw(st_val(typ))
    assert NEXTFLOW_ADAPTER.backdoor.check_type(typ) == ()
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp_root = Path(raw_tmp)
        assert_codec_laws(NEXTFLOW_ADAPTER, typ, v1, v2, tmp_root)
        mixed = abt.DynVal(materialize_val(data.draw(st_mixed_members()), tmp_root / "dyn"))
        try:
            mixed_back = decode_nextflow(encode_nextflow(mixed, types.ANY), types.ANY)
        except ValueError:
            mixed_back = mixed  # members that share no type are refused, as a typed value would be
        assert dynamics.observable_equiv(mixed_back, mixed)
        if check_nf_service_type(typ) == ():
            mv1 = materialize_val(v1, tmp_root / "svc")
            svc_raw = encode_nextflow(mv1, typ, service=True)
            assert dynamics.observable_equiv(decode_nextflow(svc_raw, typ), mv1)
    dumped = dumps_nextflow_params({"s": f"${{baseDir}}/{raw_str}", "v": encode_nextflow(v1, typ)})
    assert "$" not in dumped
    assert json.loads(dumped)["s"] == f"${{baseDir}}/{raw_str}"

    # Layer-1 staging invariant: leaf input accepted iff file-free or flat native path shape.
    def _has_path(t: types.Type) -> bool:
        if isinstance(t, (types.FileT, types.DirT, types.AnyT)):
            return True
        if isinstance(t, types.ListT):
            return _has_path(t.elem)
        if isinstance(t, types.MapT):
            return _has_path(t.value)
        if isinstance(t, types.RecordT):
            return any(_has_path(f) for f in t.fields.values())
        return isinstance(t, types.SumT) and any(_has_path(a) for a in t.arms.values())

    def _flat(t: types.Type, comp: bool = False) -> bool:
        return (isinstance(t, types.FileT) and (comp or not t.companions)) or (isinstance(t, types.DirT) and t.of is None)

    opt = types.opt_elem(typ)
    expect_ok = (
        not _has_path(typ) or _flat(typ, comp=True)
        or (opt is not None and (_flat(opt) or (isinstance(opt, types.ListT) and _flat(opt.elem))))
        or (isinstance(typ, types.ListT) and _flat(typ.elem))
    )
    probe = abt.ExecTask("probe", (abt.PortDecl("p", typ),), (), abt.Command(abt.LitWord("true")))
    pb = abt.Binding("s", abt.CallExpr(probe, (("p", abt.Var("p")),)), abt.StepMeta("s"))
    rep_p = NextflowBackdoor().compile(abt.Workflow("wp", probe.inputs, (pb,), ()))
    if expect_ok:
        assert isinstance(rep_p, Lowered)
    else:
        assert isinstance(rep_p, Refused) and rep_p.diagnostics[0].code is diagnostics.Code.E303
        assert "'p'" in rep_p.diagnostics[0].message


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_nextflow_stage3_and_service_totality(gen: GeneratedWorkflow) -> None:
    """`compile` and `compile_service` are total across arbitrary well-typed workflows; service folders are Dir inputs."""
    bd = NextflowBackdoor()
    assert_stage3_totality(bd, gen.workflow)
    svc = bd.compile_service(gen.workflow)
    assert isinstance(svc, (ServiceBundle, Refused))
    dir_inputs = {
        p.name
        for p in gen.workflow.inputs
        if isinstance(p.typ, types.DirT) or (isinstance(p.typ, types.ListT) and isinstance(p.typ.elem, types.DirT))
    }
    assert find_service_output_folders(gen.workflow) <= dir_inputs


@pytest.mark.fast
def test_nextflow_64bit_bounds_and_capability_refusals() -> None:
    """64-bit signed Long bounds and Stage-3 E301/E302/E303 refusals hold across foreign, gated, and unsafe-map tasks."""
    bd = NextflowBackdoor()
    assert NF_MAX_SAFE_INT == (1 << 63) - 1
    for bad in (NF_MAX_SAFE_INT + 1, -NF_MAX_SAFE_INT - 1):
        with pytest.raises(NfIntOverflowError) as exc_info:
            encode_nextflow(abt.IntVal(bad), types.INT)
        assert exc_info.value.diagnostic.code is diagnostics.Code.E504
        rep = bd.compile(abt.Workflow("wb", (), (), (("x", abt.Lit(abt.IntVal(bad))),)))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303

    cwl_op = abt.OpaqueTask("foreign", "cwl", {"text": "class: CommandLineTool"}, (), ())
    ct = abt.CodeTask("pyfn", "python", "mod:fn", (), (abt.OutputDecl("y", types.INT),))
    no_cap = abt.ExecTask("nocap", (), (abt.OutputDecl("y", types.INT),), abt.Command(abt.LitWord("true")))
    for task, code in (
        (cwl_op, diagnostics.Code.E301),
        (ct, diagnostics.Code.E302),
        (no_cap, diagnostics.Code.E303),
    ):
        call_args = tuple((p.name, abt.Var(p.name)) for p in task.inputs)
        binding = abt.Binding("s", abt.CallExpr(task, call_args), abt.StepMeta("s"))
        rep = bd.compile(abt.Workflow("wt", task.inputs, (binding,), ()))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is code and rep.diagnostics[0].target == "nextflow"

    # Leaf task using both `runtime.memory` and a file-free Record field ref compiles cleanly.
    rec_mem = abt.ExecTask(
        "rec_mem",
        (abt.PortDecl("box", types.RecordT({"s": types.STRING})),),
        (abt.OutputDecl("o", types.STRING, abt.TextOfCapture(abt.StdoutCapture())),),
        abt.Command(
            abt.LitWord("echo"),
            (abt.HoleWord(abt.PortRef("box", "s")), abt.HoleWord(abt.PortRef("runtime", "memory"))),
        ),
    )
    rm_step = abt.Binding("m", abt.CallExpr(rec_mem, (("box", abt.Var("box")),)), abt.StepMeta("m"))
    assert isinstance(bd.compile(abt.Workflow("wrm", rec_mem.inputs, (rm_step,), ())), Lowered)

    nf_zero = abt.OpaqueTask(
        "zero_op", "nextflow", {"text": "process zero_op {\n  script:\n  'true'\n}", "scatter_safe": False}, (), ()
    )
    gated = abt.GuardExpr(abt.PLit(abt.BoolVal(False)), abt.CallExpr(nf_zero, ()))
    mapped = abt.MapExpr("x", abt.CallExpr(nf_zero, ()), abt.Lit(abt.ListVal(()), types.ListT(types.INT)))
    for expr in (gated, mapped):
        rep_e = bd.compile(abt.Workflow("wg", (), (abt.Binding("g", expr, abt.StepMeta("g")),), ()))
        assert isinstance(rep_e, Refused) and rep_e.diagnostics[0].code is diagnostics.Code.E303


@pytest.mark.fast
def test_nextflow_service_bundle_contracts() -> None:
    """Service mode detects writable output folders (including lockstep zip) and refuses non-injective service types."""
    bd = NextflowBackdoor()
    autoseg_wf = _load_wic_wf("service/autoseg_wf.wic")
    svc = bd.compile_service(
        autoseg_wf,
        {
            "autoseg_input": abt.DirVal("input_directory"),
            "autoseg_output": abt.ListVal((abt.DirVal("segmentation-a"), abt.DirVal("segmentation-b"))),
        },
    )
    assert isinstance(svc, ServiceBundle) and svc.output_folders == frozenset({"autoseg_output"})
    assert svc.params["autoseg_output"] == [
        {"class": "Directory", "path": "segmentation-a"},
        {"class": "Directory", "path": "segmentation-b"},
    ]
    assert find_service_output_folders(_load_wic_wf("service/zip_seg.wic")) == frozenset({"outs"})

    bad_out = abt.Workflow("bad_id", autoseg_wf.inputs, autoseg_wf.bindings,
                           (("step~output", autoseg_wf.outputs[0][1]),))
    assert isinstance(bd.compile_service(bad_out), Refused)
    for bad_t in (types.opt_t(types.opt_t(types.INT)), types.FileT(companions=frozenset({".bai"}))):
        wf_bad = abt.Workflow("svc_bad", (abt.PortDecl("x", bad_t),), (), (("y", abt.Var("x")),))
        rep_bad = bd.compile_service(wf_bad)
        assert isinstance(rep_bad, Refused) and rep_bad.diagnostics[0].code is diagnostics.Code.E303

    # A guarded step holds an `Opt(Sum)` that never crosses the params or outputs boundary, so service mode accepts it.
    choice = types.SumT({"A": types.INT, "B": types.STRING})
    guarded = abt.Binding("g", abt.GuardExpr(abt.PVar("flag"), abt.Var("x")), abt.StepMeta("g"))
    inner_only = abt.Workflow(
        "svc_inner", (abt.PortDecl("x", choice), abt.PortDecl("flag", types.BOOL)), (guarded,), (("out", abt.Var("x")),)
    )
    assert isinstance(bd.compile_service(inner_only), ServiceBundle)

    # Tree-shaking omits unused runtime helpers from emitted Nextflow scripts.
    plain = bd.compile(abt.Workflow("plain", (abt.PortDecl("x", types.INT),), (), (("y", abt.Var("x")),)))
    assert isinstance(plain, Lowered)
    nf_src = plain.artifact.files["workflow.nf"]
    for absent in ("def _nf_unbox(", "def _nf_join_recs(", "def _nf_to_opaque("):
        assert absent not in nf_src
