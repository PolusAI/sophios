"""PR 3A-1 proof gates: CWL Hypothesis codec/totality properties, one-way soundness, and corpus census."""
from collections.abc import Mapping
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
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
from sophios.doors.cwl.codec import check_cwl_type, wire_test_js
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, types
from sophios.runtime._bundle import coerce_runtime_val, inline_cwl_artifact
from sophios.api.python import Tool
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
_NODE = shutil.which("node")


@st.composite
def _st_portable_exec_task(draw: st.DrawFn) -> abt.ExecTask:
    """Generate Layer-1 portable `ExecTask` values expected to round-trip `CwlBackdoor -> CwlImporter`."""
    st_ident = st.from_regex(r"[a-z][a-z0-9_]{1,8}", fullmatch=True)
    st_comp = st.frozensets(st.sampled_from((".bai", ".idx", ".tbi")), max_size=2)
    st_lit = st.from_regex(r"[A-Za-z0-9_./-]{1,12}", fullmatch=True)
    st_ver = st.from_regex(r"[1-9][0-9]?\.[0-9]", fullmatch=True)
    st_in_t: st.SearchStrategy[types.Type] = st.one_of(
        st.sampled_from((types.BOOL, types.INT, types.FLOAT, types.STRING, types.DirT())),
        st_comp.map(lambda c: types.FileT(companions=c)),
        st_comp.map(lambda c: types.ListT(types.FileT(companions=c))),
        st_comp.map(lambda c: types.opt_t(types.FileT(companions=c))),
    )

    def opt_int(hi: int) -> int | None:
        return draw(st.none() | st.integers(min_value=1, max_value=hi))

    mem_mb = opt_int(8)
    disk_mb = opt_int(8)
    gpus = opt_int(4)
    needs = abt.Needs(
        cores=opt_int(16),
        memory_bytes=mem_mb * 1024 * 1024 if mem_mb is not None else None,
        disk_bytes=disk_mb * 1024 * 1024 if disk_mb is not None else None,
        gpus=gpus,
        time_seconds=opt_int(3600),
        network=draw(st.none() | st.booleans()),
        gpu_runtime=draw(st.none() | st_ver) if gpus else None,
        gpu_capability=draw(st.none() | st_ver) if gpus else None,
    )
    inputs = tuple(abt.PortDecl(n, draw(st_in_t))
                   for n in draw(st.lists(st_ident, min_size=1, max_size=3, unique=True)))
    env = tuple((k, (draw(st_lit),))
                for k in draw(st.lists(st.from_regex(r"[A-Z][A-Z0-9_]{1,6}", fullmatch=True), max_size=2, unique=True)))
    stage = tuple(abt.StageText((fn,), (draw(st_lit),)) for fn in draw(st.lists(st_lit, max_size=1, unique=True)))
    args = tuple(abt.LitWord(draw(st_lit)) for _ in range(draw(st.integers(min_value=0, max_value=3))))
    fmt = draw(st.sampled_from((None, "text/plain", "chem/pdb", "chem/sdf", "bio/bam")))
    out_t = types.FileT(fmts=frozenset((fmt,)) if fmt else frozenset(), companions=draw(st_comp))
    use_out = draw(st.booleans())
    return abt.ExecTask(
        name="rt_tool",
        inputs=inputs,
        outputs=(abt.OutputDecl("out", out_t, abt.StdoutCapture() if use_out else abt.StderrCapture()),),
        cmd=abt.Command(abt.LitWord("echo"), args, draw(st.sampled_from((None, "alpine:3.19", "python:3.12")))),
        stdout=("out.txt",) if use_out else None,
        stderr=None if use_out else ("err.txt",),
        env=env,
        stage=stage,
        needs=needs,
    )


@pytest.mark.fast
@FAST
@given(task=_st_portable_exec_task())
def test_cwl_layer1_exec_task_roundtrip(task: abt.ExecTask) -> None:
    """Layer-1 ExecTask -> CwlBackdoor -> CwlImporter preserves ports, formats, companions, Needs, env, stage, and cmd."""
    call_args = tuple((p.name, abt.Var(p.name)) for p in task.inputs)
    wf = abt.Workflow(
        "rt_wf",
        task.inputs,
        (abt.Binding("s", abt.CallExpr(task, call_args), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    rep = CwlBackdoor().compile(wf)
    assert isinstance(rep, Lowered)
    reimported, ds = CwlImporter().load_string(rep.artifact.files["rt_wf~s.cwl"], "rt_tool")
    assert not ds and isinstance(reimported, abt.ExecTask)
    expected_glob = task.stdout if task.stdout is not None else task.stderr
    assert expected_glob is not None
    expected = replace(task, outputs=(replace(task.outputs[0], capture=abt.GlobCapture(expected_glob)),))
    assert reimported == expected


@pytest.mark.fast
@pytest.mark.skipif(_NODE is None, reason="node unavailable on this platform")
@budget(20)
@given(
    samples=st.lists(
        st_type(max_depth=2).filter(lambda t: check_cwl_type(t) == ()
                                    ).flatmap(lambda t: st_val(t).map(lambda v: (t, v))),
        min_size=1,
        max_size=6,
    )
)
def test_cwl_wire_test_js_matches_types(samples: list[tuple[types.Type, abt.Val]]) -> None:
    """Deep `wire_test_js` accepts every encoded value of its own CWL-injective type and rejects deep mismatches."""
    checks: list[tuple[Any, str, bool]] = [
        (encode_cwl(v, t), wire_test_js("v", t), True) for t, v in samples
    ]
    checks.extend([
        (1.5, wire_test_js("v", types.INT), False),
        (["a"], wire_test_js("v", types.ListT(types.INT)), False),
        (json.dumps({"k": "a"}), wire_test_js("v", types.MapT(types.INT)), False),
        ({"a": "x"}, wire_test_js("v", types.RecordT({"a": types.INT})), False),
        ({"b": 1}, wire_test_js("v", types.RecordT({"a": types.INT})), False),
        ("Z", wire_test_js("v", types.enum_t("A", "B")), False),
    ])
    js_cases = ", ".join(
        f"(function(v){{ return ({expr}) === {json.dumps(exp)}; }})({json.dumps(val)})" for val, expr, exp in checks)
    assert _NODE is not None
    proc = subprocess.run(
        [_NODE, "-e", f"console.log(JSON.stringify([{js_cases}]));"], capture_output=True, text=True, check=True)
    assert all(json.loads(proc.stdout)), proc.stdout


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


def _avro_names(node: Any) -> list[str]:
    if isinstance(node, list):
        return [n for it in node for n in _avro_names(it)]
    if isinstance(node, Mapping):
        here = [node["name"]] if node.get("type") in ("record", "enum") and isinstance(node.get("name"), str) else []
        return here + [n for v in node.values() for n in _avro_names(v)]
    return []


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_cwl_stage3_totality(gen: GeneratedWorkflow) -> None:
    """CwlBackdoor.compile is total across synthesized workflows and emits unique Avro schema names."""
    rep = assert_stage3_totality(CwlBackdoor(), gen.workflow)
    if isinstance(rep, Lowered):
        yml = YAML(typ="safe")
        for rel, text in rep.artifact.files.items():
            names = _avro_names(yml.load(text))
            assert len(names) == len(set(names)), (rel, names)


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

    for raw_bad, bad_type in (("not-a-file", types.FileT()), ("not-a-rec", types.RecordT({"a": types.INT}))):
        with pytest.raises(ValueError):
            decode_cwl(raw_bad, bad_type)


@pytest.mark.fast
def test_cwl_stage3_capability_and_cycle_refusals(tmp_path: Path) -> None:
    """Foreign Opaque yields E301, CodeTask/LoopExpr yield E302, and .wic mutual recursion yields E102."""
    bd = CwlBackdoor()
    nf_op = abt.OpaqueTask("nf_p", "nextflow", {}, (), ())
    rep_nf = bd.compile(abt.Workflow("w1", (), (abt.Binding("s", abt.CallExpr(nf_op, ()), abt.StepMeta("s")),), ()))
    assert isinstance(rep_nf, Refused) and rep_nf.diagnostics[0].code is diagnostics.Code.E301

    ct = abt.CodeTask("r_f", "r", "pkg.fn", (), (abt.OutputDecl("y", types.INT),))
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
        "false_load": "inputs: {x: {type: string, inputBinding: {loadContents: false}}}\n",
        "js_ram": "inputs: {n: long}\nrequirements: {ResourceRequirement: {ramMin: '$(inputs.n)'}}\n",
        "inline_def": "inputs: {f: {type: File, default: {class: File, contents: hi, basename: a.txt}}}\n",
    }
    for name, body in opaque_cases.items():
        text = f"cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n{body}outputs: []\n"
        t, ds = imp.load_string(text, name, base_dir=tmp_path)
        assert not ds and isinstance(t, abt.OpaqueTask), (name, type(t).__name__, ds)
        if name == "stdin_t":
            assert isinstance(t.inputs[0].typ, types.FileT)

    # Path-based File default resolves relative location and compiles cleanly on both doors.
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
        assert driver.compile_workflow(abt.Workflow("use_default", ft.inputs, (call,), ()), target=target).ok

    # Bare array -> RepeatWord; same-pos inputs sort by name; fractional cores round up; ramMax fallback; req > hint.
    lifted_text = (
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "requirements: {ResourceRequirement: {coresMin: 2.5, ramMax: 2}}\n"
        "hints: {ResourceRequirement: {coresMin: 9}}\n"
        "inputs:\n"
        "  - {id: zeta, type: string, inputBinding: {position: 1}}\n"
        "  - {id: alpha, type: string, inputBinding: {position: 1}}\n"
        "  - {id: xs, type: 'string[]', inputBinding: {position: 2}}\n"
        "outputs: []\n"
    )
    lt, lds = imp.load_string(lifted_text, "lifted")
    assert not lds and isinstance(lt, abt.ExecTask) and isinstance(lt.cmd, abt.Command)
    assert (lt.needs.cores, lt.needs.memory_bytes) == (3, 2 * 1024 * 1024)
    assert [lt.cmd.args[0], lt.cmd.args[1]] == [abt.HoleWord(abt.PortRef("alpha")), abt.HoleWord(abt.PortRef("zeta"))]
    assert isinstance(lt.cmd.args[2], abt.RepeatWord)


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
def test_a_loop_runs_only_the_tool_it_calls_per_item() -> None:
    """Per item, the CWL runs only the tools its loops call: one scattered tool step per loop, none duplicated."""
    yml = YAML(typ="safe")
    for source in _LOOPS:
        path = REPO_ROOT / source
        res = driver.compile_workflow(path, target="cwl", search_dirs=(path.parent, REPO_ROOT / "tests/core/data/cwl"))
        assert res.ok and res.artifact is not None and res.workflow is not None, res.diagnostics
        files = res.artifact.files
        scattered = [s for s in yml.load(files[res.artifact.root_file])["steps"].values() if "scatter" in s]
        runs = [yml.load(files[s["run"]])["class"] for s in scattered]
        assert runs == ["CommandLineTool"] * _loops_over_tools(res.workflow)

    echo = abt.ExecTask("f_tool", (abt.PortDecl("x", types.STRING),),
                        (abt.OutputDecl("o", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
                        abt.Command(abt.LitWord("echo"), (abt.HoleWord(abt.PortRef("x")),)))
    cons = abt.ExecTask("g_tool", (abt.PortDecl("r", types.RecordT({"o": types.STRING})),), (),
                        abt.Command(abt.LitWord("echo"), (abt.HoleWord(abt.PortRef("r", "o")),)))
    inner = abt.MapExpr("x", abt.CallExpr(echo, (("x", abt.Var("x")),)), abt.Var("xs"))
    wf = abt.Workflow("w", (abt.PortDecl("xs", types.ListT(types.STRING)),),
                      (abt.Binding("b", abt.MapExpr("r", abt.CallExpr(cons, (("r", abt.Var("r")),)), inner), abt.StepMeta("b")),), ())
    rep = CwlBackdoor().compile(wf)
    assert isinstance(rep, Lowered)
    steps = yml.load(rep.artifact.files[rep.artifact.root_file])["steps"]
    assert sum(1 for s in steps.values() if yml.load(rep.artifact.files[s["run"]])["class"] == "CommandLineTool") == 2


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
    res = driver.compile_workflow(wf, target="cwl", out=tmp_path / "out")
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
    """v1.0 tools keep network on CWL (and NOTE on Nextflow); labels emit NF `label` and CWL NOTE."""
    old = Tool.load("network/fetch_v10.cwl", base_dir=_CWL_FIX).to_kernel()
    new = Tool.load("echo_tag.cwl", base_dir=DOORS_FIXTURES.parents[1] / "surface/fixtures").to_kernel()
    assert isinstance(old, abt.ExecTask) and old.needs.network is True
    assert isinstance(new, abt.ExecTask) and new.needs.network is None

    old_args = tuple((p.name, abt.Var(p.name)) for p in old.inputs)
    net_wf = abt.Workflow("net", old.inputs, (abt.Binding("s", abt.CallExpr(old, old_args), abt.StepMeta("s")),), ())
    nf_net = NextflowBackdoor().compile(net_wf)
    assert isinstance(nf_net, Lowered)
    assert [d.code for d in nf_net.notes if d.severity is diagnostics.Severity.NOTE] == [diagnostics.Code.E303]

    labeled_t = abt.ExecTask(
        "lbl_t", (), (), abt.Command(abt.LitWord("true")), labels=frozenset({"task_lbl", "high-mem", "tier=fast"}),
    )
    sub = abt.Workflow(
        "sub_lbl", (),
        (abt.Binding("inner", abt.CallExpr(labeled_t, ()), abt.StepMeta("inner", labels=frozenset({"inner_lbl"}))),),
        (),
    )
    top = abt.Workflow(
        "top_lbl", (),
        (abt.Binding("outer", abt.CallExpr(sub, ()), abt.StepMeta("outer", labels=frozenset({"outer_lbl"}))),),
        (),
    )
    nf_lbl = NextflowBackdoor().compile(top)
    assert isinstance(nf_lbl, Lowered)
    nf_src = nf_lbl.artifact.files["workflow.nf"]
    for lbl in ("inner_lbl", "outer_lbl", "task_lbl", "tier=fast"):
        assert f"label '{lbl}'" in nf_src
    assert "label 'high-mem'" not in nf_src
    nf_lbl_notes = [d for d in nf_lbl.notes if d.severity is diagnostics.Severity.NOTE]
    assert [d.code for d in nf_lbl_notes] == [diagnostics.Code.E303] and "high-mem" in nf_lbl_notes[0].message

    opaque_nf = abt.OpaqueTask(
        "op_nf", "nextflow", {"text": "process OP {\n  script:\n  \"true\"\n}\n"}, (), (),
    )
    op_wf = abt.Workflow(
        "op_lbl", (),
        (abt.Binding("o", abt.CallExpr(opaque_nf, ()), abt.StepMeta("o", labels=frozenset({"gpu"}))),),
        (),
    )
    nf_op = NextflowBackdoor().compile(op_wf)
    assert isinstance(nf_op, Lowered)
    assert [d.code for d in nf_op.notes if d.severity is diagnostics.Severity.NOTE] == [diagnostics.Code.E303]

    cwl_lbl = CwlBackdoor().compile(top)
    assert isinstance(cwl_lbl, Lowered)
    cwl_notes = [d for d in cwl_lbl.notes if d.severity is diagnostics.Severity.NOTE]
    assert [d.code for d in cwl_notes] == [diagnostics.Code.E303]
    for lbl in ("inner_lbl", "outer_lbl", "task_lbl", "high-mem"):
        assert lbl in cwl_notes[0].message


@pytest.mark.fast
def test_cwl_nullable_list_and_multi_file_formats(tmp_path: Path) -> None:
    """List/Opt File formats and companions lower & run cleanly; multi-format CWL inputs stay portable."""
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
    res_m = driver.compile_workflow(wf_m, target="cwl", out=tmp_path / "out_m")
    assert res_m.ok and res_m.artifact is not None and res_m.root_path is not None, res_m.diagnostics
    mtool = YAML(typ="safe").load(res_m.artifact.files["typed_files~s.cwl"])
    assert mtool["inputs"]["in_bams"]["secondaryFiles"] == [".bai"]
    assert mtool["outputs"]["pdbs"]["format"] == "https://edamontology.org/format_1476"
    assert "format" not in mtool["outputs"]["opt_miss"]
    if HAS_CWLTOOL:
        rc, out, logs = run_cwltool(res_m.root_path, {"in_bams": []}, tmp_path / "run_m")
        assert rc == 0 and out is not None, logs
        assert [f["format"] for f in out["pdbs"]] == ["https://edamontology.org/format_1476"] * 2
        assert out["opt_hit"]["format"] == "https://edamontology.org/format_1476"
        assert out["opt_miss"] is None

    loaded, ds = CwlImporter().load_string(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "$namespaces:\n  edam: https://edamontology.org/\n"
        "inputs:\n  crd: {type: File, format: [edam:format_1476, edam:format_2033], inputBinding: {position: 1}}\n"
        "outputs:\n  out: {type: File, format: edam:format_1476, outputBinding: {glob: '*.pdb'}}\n",
        "multi_fmt",
    )
    assert not ds and isinstance(loaded, abt.ExecTask)
    assert loaded.inputs[0].typ == types.file_t("chem/pdb", "edam/format_2033")


@pytest.mark.fast
def test_cwl_pack_handles_schema_dict_and_reports_errors() -> None:
    """Packing accepts dict-form SchemaDefRequirement $import and turns malformed $import failures into E303."""
    pack_dir = _CWL_FIX / "pack"

    def _wrap(name: str, task: abt.Task) -> abt.Workflow:
        return abt.Workflow(
            name, (abt.PortDecl("msg", types.STRING),),
            (abt.Binding("s", abt.CallExpr(task, (("msg", abt.Var("msg")),)), abt.StepMeta("s")),),
            (("out", abt.FieldExpr(abt.Var("s"), "out")),),
        )

    good, ds = CwlImporter().load(pack_dir / "schema_dict.cwl", "schema_dict.cwl")
    assert not ds and isinstance(good, abt.OpaqueTask)
    assert isinstance(CwlBackdoor().compile(_wrap("pack_ok", good)), Lowered)

    bad = abt.OpaqueTask(
        "bad_import", "cwl",
        {"text": (pack_dir / "bad_import.cwl").read_text(encoding="utf-8"), "path": str(pack_dir / "bad_import.cwl")},
        (abt.PortDecl("msg", types.STRING),), (abt.OutputDecl("out", types.FileT()),),
    )
    refused = CwlBackdoor().compile(_wrap("pack_bad", bad))
    assert isinstance(refused, Refused) and [d.code for d in refused.diagnostics] == [diagnostics.Code.E303]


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
    res = driver.compile_workflow(source, target="cwl", out=tmp_path / "compiled")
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
