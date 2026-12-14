"""PR 3A-1 proof gates: CWL Hypothesis codec/totality properties, one-way soundness, and corpus census."""
from collections.abc import Mapping
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from typing import Any, Final
from hypothesis import given, strategies as st
import pytest
from ruamel.yaml import YAML

from core.budgets import budget
from core.helpers import REPO_ROOT
from properties.kernel.gen import GeneratedWorkflow, st_mixed_members, st_type, st_typed_workflow, st_val, st_variant
from sophios import diagnostics, driver, std
from sophios.doors.cwl import CWL_MAX_SAFE_INT, CwlBackdoor, CwlImporter, CwlIntOverflowError, decode_cwl, encode_cwl
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, types
from sophios.runtime._bundle import coerce_runtime_val, inline_cwl_artifact
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import String
from .harness import (
    CWL_ADAPTER,
    DOORS_FIXTURES,
    HAS_CWLTOOL,
    assert_codec_laws,
    assert_stage3_totality,
    run_cwltool,
    validate_cwl,
)

FAST = budget(120)
_CWL_FIX = DOORS_FIXTURES / "cwl"


@pytest.mark.fast
@FAST
@given(data=st.data())
def test_cwl_codec_roundtrip_and_injectivity(data: st.DataObject) -> None:
    """Generated Kernel types either fail check_type with E303 or round-trip injectively on CWL; a Dyn value
    whose members differ at any depth is written as plain JSON; a File job input keeps its companions."""
    typ = data.draw(st_type(max_depth=2))
    v1 = data.draw(st_val(typ))
    v2 = data.draw(st_val(typ))
    with tempfile.TemporaryDirectory() as raw_tmp:
        assert_codec_laws(CWL_ADAPTER, typ, v1, v2, Path(raw_tmp))
    mixed_wire = encode_cwl(abt.DynVal(data.draw(st_mixed_members())), types.ANY)
    assert json.loads(json.dumps(mixed_wire)) == mixed_wire
    file_t = data.draw(st_variant(types.FileT()))
    file_v = data.draw(st_val(file_t))
    assert isinstance(file_t, types.FileT) and isinstance(file_v, abt.FileVal)
    unhashed = replace(file_v, sha256="", companions=tuple((s, replace(c, sha256="")) for s, c in file_v.companions))
    for job_value in (encode_cwl(file_v, file_t), file_v.loc):
        assert coerce_runtime_val(job_value, file_t, port_name="f") == unhashed


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_cwl_stage3_totality(gen: GeneratedWorkflow) -> None:
    """CwlBackdoor.compile is total across arbitrary synthesized well-typed Kernel workflows."""
    assert_stage3_totality(CwlBackdoor(), gen.workflow)


@pytest.mark.fast
def test_cwl_injectivity_and_int_domain_boundaries() -> None:
    """Non-injective sums (including Int | Float), >53-bit ints, foreign Opaque, and Code/Loop fail loudly."""
    bd = CwlBackdoor()
    assert bd.check_type(types.SumT({"File": types.FileT(), "Dir": types.DirT()})) == ()
    for bad_t in (
        types.opt_t(types.opt_t(types.INT)),
        types.opt_t(types.SumT({"Unit": types.UNIT, "Int": types.INT})),
        types.SumT({"Alpha": types.INT, "Beta": types.FLOAT}),
        types.SumT({"String": types.STRING, "Enum": types.enum_t("A", "B")}),
        types.MapT(types.FileT()),
    ):
        ds = bd.check_type(bad_t)
        assert ds and ds[0].code is diagnostics.Code.E303

    assert decode_cwl(encode_cwl(abt.IntVal(CWL_MAX_SAFE_INT), types.INT), types.INT) == abt.IntVal(CWL_MAX_SAFE_INT)
    for bad_n in (CWL_MAX_SAFE_INT + 1, -(CWL_MAX_SAFE_INT + 1)):
        with pytest.raises(CwlIntOverflowError) as exc_info:
            encode_cwl(abt.IntVal(bad_n), types.INT)
        assert exc_info.value.diagnostic.code is diagnostics.Code.E504
        rep = bd.compile(abt.Workflow("big", (), (), (("y", abt.Lit(abt.IntVal(bad_n), types.INT)),)))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303


@pytest.mark.fast
def test_cwl_stage3_capability_and_cycle_refusals(tmp_path: Path) -> None:
    """Foreign Opaque yields E301, CodeTask/LoopExpr yield E302, and .wic mutual recursion yields E102."""
    bd = CwlBackdoor()
    nf_op = abt.OpaqueTask("nf_p", "nextflow", {}, (), ())
    rep_nf = bd.compile(abt.Workflow("w1", (), (abt.Binding("s", abt.CallExpr(nf_op, ()), abt.StepMeta("s")),), ()))
    assert isinstance(rep_nf, Refused) and rep_nf.diagnostics[0].code is diagnostics.Code.E301

    ct = abt.CodeTask("py_f", "python", "m:f", (), (abt.OutputDecl("y", types.INT),))
    rep_ct = bd.compile(abt.Workflow("w2", (), (abt.Binding("s", abt.CallExpr(ct, ()), abt.StepMeta("s")),), ()))
    assert isinstance(rep_ct, Refused) and rep_ct.diagnostics[0].code is diagnostics.Code.E302

    loop = abt.LoopExpr(abt.Lit(abt.IntVal(0)), 2, "i", abt.PLit(abt.BoolVal(True)), abt.Var("i"))
    rep_lp = bd.compile(abt.Workflow("w3", (), (abt.Binding("s", loop, abt.StepMeta("s")),), (("y", abt.Var("s")),)))
    assert isinstance(rep_lp, Refused) and rep_lp.diagnostics[0].code is diagnostics.Code.E302

    z_op = abt.OpaqueTask(
        "z_op", "cwl", {"text": "cwlVersion: v1.2\nclass: CommandLineTool\ninputs: []\noutputs: []\n"}, (), ())
    rep_after = bd.compile(
        abt.Workflow(
            "w4", (),
            (
                abt.Binding("a", abt.CallExpr(z_op, ()), abt.StepMeta("a")),
                abt.Binding("b", abt.AfterExpr(("a",), abt.Lit(abt.IntVal(1))), abt.StepMeta("b")),
            ),
            (("y", abt.Var("b")),),
        )
    )
    assert isinstance(rep_after, Refused) and rep_after.diagnostics[0].code is diagnostics.Code.E303

    cyc = driver.compile_workflow(_CWL_FIX / "cycle/a.wic", target="cwl")
    assert not cyc.ok and any(d.code is diagnostics.Code.E102 for d in cyc.diagnostics)
    for name in sorted(std.STD_TOOLS):
        assert isinstance(driver.load(name, base_dir=tmp_path).to_kernel(), (abt.ExecTask, abt.ScriptTask))


@pytest.mark.fast
def test_cwl_importer_allowlist_and_bindings(tmp_path: Path) -> None:
    """Unsupported CWL bindings/features fall back to OpaqueTask; lifted ExecTask honors sort order and precedence."""
    imp = CwlImporter()
    opaque_cases: dict[str, str] = {
        "arr_pref": "inputs: {xs: {type: 'string[]', inputBinding: {prefix: --in}}}\n",
        "opt_arr_pref": "inputs: {xs: {type: 'string[]?', inputBinding: {prefix: --in}}}\n",
        "arr_vf": "inputs: {xs: {type: 'string[]', inputBinding: {valueFrom: K}}}\n",
        "arr_item_ib": "inputs: {xs: {type: {type: array, items: string, inputBinding: {prefix: -I}}, inputBinding: {}}}\n",
        "rec_fld_ib": "inputs: {r: {type: {type: record, fields: [{name: a, type: string, inputBinding: {prefix: -a}}]}, inputBinding: {}}}\n",
        "stdin_t": "inputs: {i: stdin}\n",
        "succ_codes": "successCodes: [0, 3]\ninputs: []\n",
        "esc_expr": "arguments: ['\\$(inputs.x)']\ninputs: {x: string}\n",
        "expr_pos": "inputs: {x: {type: string, inputBinding: {position: '$(1+1)'}}}\n",
    }
    for name, body in opaque_cases.items():
        p = tmp_path / f"{name}.cwl"
        p.write_text(
            f"cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n{body}outputs: []\n", encoding="utf-8")
        t, ds = imp.load(p, p.name)
        assert not ds and isinstance(t, abt.OpaqueTask), (name, type(t).__name__, ds)
        if name == "stdin_t":
            assert isinstance(t.inputs[0].typ, types.FileT)

    # Path-based File default stays portable ExecTask (resolving relative location); inline contents stays OpaqueTask.
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    fdef = tmp_path / "fdef.cwl"
    fdef.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [cat]\n"
        "inputs: {f: {type: File, default: {class: File, location: a.txt}}}\noutputs: []\n",
        encoding="utf-8",
    )
    ft, fds = imp.load(fdef, fdef.name)
    assert not fds and isinstance(ft, abt.ExecTask) and isinstance(ft.inputs[0].default, abt.FileVal)
    assert Path(ft.inputs[0].default.loc) == (tmp_path / "a.txt").resolve()
    call = abt.Binding("read", abt.CallExpr(ft, (("f", abt.Var("f")),)), abt.StepMeta("read"))
    for target in ("cwl", "nextflow"):
        result = driver.compile_workflow(abt.Workflow("use_default", ft.inputs, (call,), ()), target=target)
        assert result.ok, result.diagnostics

    fcontents = tmp_path / "fcontents.cwl"
    fcontents.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [cat]\n"
        "inputs: {f: {type: File, default: {class: File, contents: hi, basename: a.txt}}}\noutputs: []\n",
        encoding="utf-8",
    )
    fc, fcds = imp.load(fcontents, fcontents.name)
    assert not fcds and isinstance(fc, abt.OpaqueTask)

    # Bare array lifts to RepeatWord; same-position inputs sort by name; requirements override hints.
    lifted = tmp_path / "lifted.cwl"
    lifted.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "requirements: {ResourceRequirement: {coresMin: 1}}\n"
        "hints: {ResourceRequirement: {coresMin: 3}}\n"
        "inputs:\n"
        "  - {id: zeta, type: string, inputBinding: {position: 1}}\n"
        "  - {id: alpha, type: string, inputBinding: {position: 1}}\n"
        "  - {id: xs, type: 'string[]', inputBinding: {position: 2}}\n"
        "outputs: []\n",
        encoding="utf-8",
    )
    lt, lds = imp.load(lifted, lifted.name)
    assert not lds and isinstance(lt, abt.ExecTask) and isinstance(lt.cmd, abt.Command)
    assert lt.needs.cores == 1
    assert [lt.cmd.args[0], lt.cmd.args[1]] == [abt.HoleWord(abt.PortRef("alpha")), abt.HoleWord(abt.PortRef("zeta"))]
    assert isinstance(lt.cmd.args[2], abt.RepeatWord)


@pytest.mark.fast
@pytest.mark.parametrize(
    ("reqs", "kind", "cores", "memory"),
    [
        ("inputs: []\nrequirements: {ResourceRequirement: {coresMin: 2.5}}\n", abt.ExecTask, 3, None),
        ("inputs: []\nrequirements: {ResourceRequirement: {ramMax: 2}}\n", abt.ExecTask, None, 2 * 1024 * 1024),
        (
            "requirements:\n  - class: ResourceRequirement\n    ramMin: $(inputs.n)\n"
            "inputs:\n  - id: n\n    type: long\n",
            abt.OpaqueTask,
            None,
            None,
        ),
    ],
)
def test_cwl_resource_requirement_picks_a_whole_minimum(
    reqs: str, kind: type[abt.Task], cores: int | None, memory: int | None, tmp_path: Path,
) -> None:
    """A fractional core count rounds up. ramMax applies only when ramMin is absent. JavaScript stays foreign."""
    path = tmp_path / "tool.cwl"
    path.write_text(
        f"cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n{reqs}outputs: []\n",
        encoding="utf-8",
    )
    task, ds = CwlImporter().load(path, path.name)
    assert not ds and isinstance(task, kind)
    assert (task.needs.cores, task.needs.memory_bytes) == (cores, memory)


_LOOPS: Final = ("tests/properties/surface/fixtures/forms/each_items.wic", "tests/core/scattering_scaling.wic")


def _loops_over_tools(wf: abt.Workflow) -> int:
    """How many bindings call a tool inside one or more loops."""
    count = 0
    for binding in wf.bindings:
        body = binding.expr
        while isinstance(body, abt.MapExpr):
            body = body.body
        count += isinstance(binding.expr, abt.MapExpr) and isinstance(body, abt.CallExpr)
    return count


@pytest.mark.fast
@pytest.mark.parametrize("source", _LOOPS)
def test_a_loop_runs_only_the_tool_it_calls_per_item(source: str) -> None:
    """Per item, the CWL runs only the tools its loops call: one scattered tool step per loop, none for an output."""
    path = REPO_ROOT / source
    res = driver.compile_workflow(path, target="cwl", search_dirs=(path.parent, REPO_ROOT / "tests/core/data/cwl"))
    assert res.ok and res.artifact is not None and res.workflow is not None, res.diagnostics
    files = res.artifact.files
    scattered = [step for step in YAML(typ="safe").load(files[res.artifact.root_file])[
        "steps"].values() if "scatter" in step]
    runs = [YAML(typ="safe").load(files.get(step["run"])
                                  or files[f"_tools/{step['run']}"])["class"] for step in scattered]
    assert runs == ["CommandLineTool"] * _loops_over_tools(res.workflow)


@pytest.mark.fast
def test_cwl_importer_coerces_string_file_dir_defaults(tmp_path: Path) -> None:
    """Legacy CWL v1.0 string defaults on File/Dir coerce into typed FileVal/DirVal and keep the tool portable."""
    cwl = tmp_path / "str_defaults.cwl"
    cwl.write_text(
        "cwlVersion: v1.0\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "$namespaces:\n  edam: https://edamontology.org/\n"
        "inputs:\n"
        "  sdf:\n    type: File\n    format: [edam:format_3814]\n    default: system.sdf\n"
        "    inputBinding: {prefix: --sdf}\n"
        "  work:\n    type: Directory\n    default: out_dir\n"
        "    inputBinding: {prefix: --work}\n"
        "outputs:\n  out: {type: stdout}\nstdout: out.txt\n",
        encoding="utf-8",
    )
    task, ds = CwlImporter().load(cwl, cwl.name)
    assert not ds and isinstance(task, abt.ExecTask)
    in_map = {p.name: p for p in task.inputs}
    assert in_map["sdf"].default == abt.FileVal(loc="system.sdf", basename="system.sdf", fmt="chem/sdf")
    assert in_map["work"].default == abt.DirVal(loc="out_dir")
    wf = abt.Workflow(
        "str_def_wf",
        (abt.PortDecl("sdf", in_map["sdf"].typ), abt.PortDecl("work", in_map["work"].typ)),
        (abt.Binding("s", abt.CallExpr(task, (("sdf", abt.Var("sdf")), ("work", abt.Var("work")))), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    res = driver.compile_workflow(wf, target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None, res.diagnostics
    validate_cwl(res.root_path)

    spaced = tmp_path / "a b.txt"
    spaced.write_text("uri ok", encoding="utf-8")
    dec = decode_cwl({"class": "File", "location": spaced.resolve().as_uri()}, types.FileT())
    assert isinstance(dec, abt.FileVal) and Path(dec.loc) == spaced.resolve() and dec.sha256


_CUDA = DOORS_FIXTURES / "cwl" / "cuda"


def _cuda_hints(files: Mapping[str, str]) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for text in files.values():
        loaded = YAML(typ="safe").load(text)
        if not isinstance(loaded, dict):
            continue
        entries = list(loaded.get("hints") or []) + list(loaded.get("requirements") or [])
        for entry in entries:
            if isinstance(entry, dict) and str(entry.get("class", "")).endswith("CUDARequirement"):
                found.append(dict(entry))
    return found


@pytest.mark.fast
@pytest.mark.parametrize(
    ("name", "kind", "gpus", "runtime", "capability"),
    [
        ("count_and_strings.cwl", abt.ExecTask, 2, "12.6", "8.0"),
        ("count_only.cwl", abt.ExecTask, 4, None, None),
        ("absent_count.cwl", abt.ExecTask, 1, "12.6", "3.0"),
        ("blank_version.cwl", abt.ExecTask, 1, None, "3.0"),
        ("js_count.cwl", abt.OpaqueTask, None, "12.6", "3.0"),
        ("cap_list.cwl", abt.OpaqueTask, 1, "12.6", None),
        ("req_overrides_hint.cwl", abt.ExecTask, 3, "12.6", "8.0"),
    ],
)
def test_cwl_cuda_requirement_fills_needs(
    name: str,
    kind: type[abt.Task],
    gpus: int | None,
    runtime: str | None,
    capability: str | None,
) -> None:
    """A CUDA requirement fills Needs, and a list or a non-numeric count stays foreign."""
    path = _CUDA / name
    task, ds = CwlImporter().load(path, path.name)
    assert not ds and isinstance(task, kind)
    assert (task.needs.gpus, task.needs.gpu_runtime, task.needs.gpu_capability) == (gpus, runtime, capability)


@pytest.mark.fast
@pytest.mark.parametrize(
    ("name", "hint", "noted"),
    [
        (
            "count_and_strings.cwl",
            {
                "class": "cwltool:CUDARequirement",
                "cudaVersionMin": "12.6",
                "cudaComputeCapability": "8.0",
                "cudaDeviceCountMin": 2,
            },
            True,
        ),
        (
            "count_only.cwl",
            {"class": "cwltool:CUDARequirement", "cudaDeviceCountMin": 4},
            False,
        ),
    ],
)
def test_gpu_scheduler_strings_lower_on_cwl_and_note_on_nextflow(
    name: str, hint: dict[str, object], noted: bool
) -> None:
    """CWL emits the author's CUDA fields. Nextflow notes runtime and capability and still requests the count."""
    path = _CUDA / name
    task, ds = CwlImporter().load(path, path.name)
    assert not ds and isinstance(task, abt.ExecTask)
    wf = abt.Workflow("gpu", (), (abt.Binding("s", abt.CallExpr(task, ()), abt.StepMeta("s")),), ())
    cwl = CwlBackdoor().compile(wf)
    assert isinstance(cwl, Lowered) and _cuda_hints(cwl.artifact.files) == [hint]
    nf = NextflowBackdoor().compile(wf)
    assert isinstance(nf, Lowered)
    notes = [d for d in nf.notes if d.severity is diagnostics.Severity.NOTE]
    assert [d.code for d in notes] == ([diagnostics.Code.E303] if noted else [])
    assert f"accelerator {hint['cudaDeviceCountMin']}" in nf.artifact.files["workflow.nf"]


@pytest.mark.fast
def test_cwl_v10_tool_keeps_network_access() -> None:
    """A v1.0 tool had network with no NetworkAccess, as cwltool's upgrade keeps it; a v1.2 tool does not."""
    old = Tool.load("network/fetch_v10.cwl", base_dir=_CWL_FIX).to_kernel()
    new = Tool.load("legacy/synth/mk_file.cwl", base_dir=DOORS_FIXTURES).to_kernel()
    assert isinstance(old, abt.ExecTask) and old.needs.network is True
    assert isinstance(new, abt.ExecTask) and new.needs.network is None


@pytest.mark.fast
def test_cwl_edam_format_compiles_to_the_iri_the_tool_declared(tmp_path: Path) -> None:
    """An output format declared under the https EDAM namespace is written back as that same IRI."""
    mk_file = Tool.load("legacy/synth/mk_file.cwl", base_dir=DOORS_FIXTURES)
    wf_in = Inputs(name=String)
    step = Step("mk", mk_file).bind(name=wf_in.name)
    wf = Workflow("edam_wf", inputs=wf_in, steps=[step], outputs=Outputs(file=step.outputs.file))
    res = driver.compile_workflow(wf.to_kernel(), target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.artifact is not None, res.diagnostics
    tool = YAML(typ="safe").load(res.artifact.files["_tools/mk_file.cwl"])
    assert tool["outputs"]["file"]["format"] == "https://edamontology.org/format_2330"

    # List(File(fmt)), Opt(File(fmt)), and List(File(companions)) carry format and secondaryFiles cleanly.
    pdb_t = types.file_t("chem/pdb")
    bam_t = types.FileT(companions=frozenset({".bai"}))
    multi = abt.ScriptTask(
        "emit_typed",
        (abt.PortDecl("in_bams", types.ListT(bam_t)),),
        (
            abt.OutputDecl("pdbs", types.ListT(pdb_t), abt.GlobCapture(("*.pdbqt",))),
            abt.OutputDecl("opt_hit", types.opt_t(pdb_t), abt.GlobCapture(("hit.pdbqt",))),
            abt.OutputDecl("opt_miss", types.opt_t(pdb_t), abt.GlobCapture(("miss.pdbqt",))),
            abt.OutputDecl("out_bams", types.ListT(bam_t), abt.GlobCapture(("*.bam",))),
        ),
        "printf a > a.pdbqt; printf b > hit.pdbqt\n",
    )
    wf_m = abt.Workflow(
        "typed_files",
        (abt.PortDecl("in_bams", types.ListT(bam_t)),),
        (abt.Binding("s", abt.CallExpr(multi, (("in_bams", abt.Var("in_bams")),)), abt.StepMeta("s")),),
        tuple((o.name, abt.FieldExpr(abt.Var("s"), o.name)) for o in multi.outputs),
    )
    res_m = driver.compile_workflow(wf_m, target="cwl", out_dir=tmp_path / "out_m")
    assert res_m.ok and res_m.artifact is not None and res_m.root_path is not None, res_m.diagnostics
    mtool = YAML(typ="safe").load(res_m.artifact.files["_tools/emit_typed.cwl"])
    assert mtool["inputs"]["in_bams"]["secondaryFiles"] == [".bai"]
    assert mtool["outputs"]["pdbs"]["format"] == "https://edamontology.org/format_1476"
    assert "format" not in mtool["outputs"]["opt_miss"]
    assert mtool["outputs"]["out_bams"]["secondaryFiles"] == [".bai"]
    if HAS_CWLTOOL:
        rc, out, logs = run_cwltool(res_m.root_path, {"in_bams": []}, tmp_path / "run_m")
        assert rc == 0 and out is not None, logs
        assert [f["format"] for f in out["pdbs"]] == ["https://edamontology.org/format_1476"] * 2
        assert out["opt_hit"]["format"] == "https://edamontology.org/format_1476"
        assert out["opt_miss"] is None

    # Multi-format CWL input imports losslessly as File(f1 | f2) without turning opaque.
    multi_cwl = tmp_path / "multi_fmt.cwl"
    multi_cwl.write_text(
        "cwlVersion: v1.2\n"
        "class: CommandLineTool\n"
        "baseCommand: [echo]\n"
        "$namespaces:\n"
        "  edam: https://edamontology.org/\n"
        "inputs:\n"
        "  crd:\n"
        "    type: File\n"
        "    format: [edam:format_1476, edam:format_2033]\n"
        "    inputBinding: { position: 1 }\n"
        "outputs:\n"
        "  out:\n"
        "    type: File\n"
        "    format: edam:format_1476\n"
        "    outputBinding: { glob: '*.pdb' }\n",
        encoding="utf-8",
    )
    loaded = Tool.load(multi_cwl).to_kernel()
    assert isinstance(loaded, abt.ExecTask)
    assert loaded.inputs[0].typ == types.file_t("chem/pdb", "edam/format_2033")


@pytest.mark.fast
def test_cwl_pack_handles_schema_dict_and_reports_errors() -> None:
    """Packing accepts dict-form SchemaDefRequirement $import and turns malformed $import failures into E303."""
    pack_dir = _CWL_FIX / "pack"
    good, ds = CwlImporter().load(pack_dir / "schema_dict.cwl", "schema_dict.cwl")
    assert not ds and isinstance(good, abt.OpaqueTask)
    good_wf = abt.Workflow(
        "pack_ok",
        (abt.PortDecl("msg", types.STRING),),
        (abt.Binding("s", abt.CallExpr(good, (("msg", abt.Var("msg")),)), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    assert isinstance(CwlBackdoor().compile(good_wf), Lowered)

    bad = abt.OpaqueTask(
        "bad_import",
        "cwl",
        {"text": (pack_dir / "bad_import.cwl").read_text(encoding="utf-8"), "path": str(pack_dir / "bad_import.cwl")},
        (abt.PortDecl("msg", types.STRING),),
        (abt.OutputDecl("out", types.FileT()),),
    )
    bad_wf = abt.Workflow(
        "pack_bad",
        (abt.PortDecl("msg", types.STRING),),
        (abt.Binding("s", abt.CallExpr(bad, (("msg", abt.Var("msg")),)), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    refused = CwlBackdoor().compile(bad_wf)
    assert isinstance(refused, Refused)
    assert [d.code for d in refused.diagnostics] == [diagnostics.Code.E303]


_V12 = Path(__file__).resolve().parents[3] / "tests" / "core" / "data" / "cwl-v1.2"
_V12_CASES = YAML(typ="safe").load((_V12 / "cases.yaml").read_text(encoding="utf-8"))


def _comparable_outputs(value: Any) -> Any:
    """Ignore run-specific locations of files and directories, keeping checksums and ordinary record fields."""
    if isinstance(value, dict):
        file_object = value.get("class") in ("File", "Directory")
        return {k: _comparable_outputs(v) for k, v in value.items() if not (file_object and k in ("location", "path"))}
    if isinstance(value, list):
        return [_comparable_outputs(item) for item in value]
    return value


@pytest.mark.fast
@pytest.mark.needs_cwltool
@pytest.mark.parametrize("case", _V12_CASES, ids=[case["id"] for case in _V12_CASES])
def test_a_cwl_v12_workflow_compiles_through_the_door(case: dict[str, Any], tmp_path: Path) -> None:
    """Preserve optional inputs and match plain cwltool on every case with a job."""
    source = _V12 / case["tool"]
    res = driver.compile_workflow(source, target="cwl", out_dir=tmp_path / "compiled")
    assert res.ok and res.workflow is not None, (case["id"], [(d.code, d.message) for d in res.diagnostics])
    assert set(case.get("optional", ())) <= {port.name for port in res.workflow.inputs if port.default is not None}
    if "job" in case:
        assert res.root_path is not None
        job = _V12 / case["job"]
        rc, expected, logs = run_cwltool(source, job, tmp_path / "direct")
        assert rc == 0, logs
        assert res.artifact is not None
        _, embedded = inline_cwl_artifact(res.artifact)
        inline_root = driver.write_artifact(embedded, tmp_path / "inlined")
        for form, root in (("wrapped", res.root_path), ("embedded", inline_root)):
            rc, actual, logs = run_cwltool(root, job, tmp_path / form)
            assert rc == 0, logs
            assert _comparable_outputs(actual) == _comparable_outputs(expected), form


@pytest.mark.fast
def test_a_root_cwl_workflow_is_refused_on_nextflow() -> None:
    """The wrapped document stays opaque CWL, so Nextflow refuses it."""
    res = driver.compile_workflow(_V12 / _V12_CASES[0]["tool"], target="nextflow")
    assert any(d.code is diagnostics.Code.E301 for d in res.diagnostics)


@pytest.mark.fast
def test_a_root_command_line_tool_stays_a_tool(tmp_path: Path) -> None:
    """A root CommandLineTool is not a workflow, with or without the old bypass."""
    path = tmp_path / "echo.cwl"
    path.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\ninputs: []\noutputs: []\n",
        encoding="utf-8",
    )
    res = driver.compile_workflow(path, target="cwl")
    assert any(d.code is diagnostics.Code.E102 for d in res.diagnostics)
