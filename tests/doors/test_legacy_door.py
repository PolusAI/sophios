"""PR 3A-2 proof gates: quarantined 0.0.1 legacy door, one-way conformance, 46-case infer suite, and corpus."""
import asyncio
from collections.abc import Mapping
from pathlib import Path
import shutil
from typing import Any
from hypothesis import given, strategies as st
import pytest
from ruamel.yaml import YAML

from sophios import diagnostics, driver
from sophios.api.python import Workflow
from sophios.runners import Toil
from sophios.doors import legacy
from sophios.doors.legacy.infer import LegacyGraph
from sophios.doors.legacy.parse import InlineLiteral, LegacyStep, LegacyStepOverride
from sophios.doors.legacy.wire import OverrideLayer, _apply_step_overrides
from sophios.kernel import abt, dynamics, statics
from .harness import (
    CWL_ADAPTER,
    DOORS_FIXTURES,
    HAS_CWLTOOL,
    assert_no_proprietary_keys,
    assert_one_way_conformance,
    checkouts_root,
    validate_cwl,
)

_LEG_FIX = DOORS_FIXTURES / "legacy"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_legacy_wf(wic_path: Path, search_dirs: list[Path]) -> abt.Workflow:
    res = driver.compile_workflow(wic_path, search_dirs=search_dirs)
    assert res.ok and res.workflow is not None, res.diagnostics
    return res.workflow


@pytest.mark.fast
def test_version_direction_and_dropped_constructs(tmp_path: Path) -> None:
    """0.2.0->0.0.1 succeeds; 0.0.1->0.2.0 is E207 (no std fallback); !cwl/when/requirements/0.1.0 are E102."""
    vdir = _LEG_FIX / "version_dir"
    ok_res = driver.compile_workflow(
        vdir / "caller_v02.wic", search_dirs=[_REPO_ROOT / "cwl_adapters"], out_dir=tmp_path / "ok_out"
    )
    assert ok_res.ok and ok_res.root_path is not None and ok_res.artifact is not None
    assert_no_proprietary_keys(ok_res.artifact.files)
    validate_cwl(ok_res.root_path)

    no_std = driver.compile_workflow(vdir / "legacy_sub.wic")
    assert not no_std.ok and any(d.code is diagnostics.Code.E104 for d in no_std.diagnostics)

    e207 = driver.compile_workflow(vdir / "legacy_calls_v02.wic")
    assert not e207.ok and any(d.code is diagnostics.Code.E207 for d in e207.diagnostics)

    for dropped in sorted((_LEG_FIX / "dropped").glob("*.wic")):
        res = driver.compile_workflow(dropped)
        assert not res.ok and any(d.code is diagnostics.Code.E102 for d in res.diagnostics), dropped.name


@pytest.mark.skipif(not HAS_CWLTOOL, reason="cwltool / POSIX tools required")
@pytest.mark.parametrize("rel_wic", ("impls/root.wic", "scatter/sc.wic"))
def test_legacy_elaborated_one_way_conformance(rel_wic: str, tmp_path: Path) -> None:
    """0.0.1 implementations/overrides/anchors and flat_crossproduct scatter conform one-way to dynamics."""
    wf = _load_legacy_wf(_LEG_FIX / rel_wic, [_LEG_FIX / "unix_tools"])
    ora = assert_one_way_conformance(CWL_ADAPTER, wf, {}, tmp_path)
    assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
    if rel_wic == "impls/root.wic":
        out_f = ora.value.fields["final_file"]
        assert isinstance(out_f, abt.FileVal) and Path(out_f.loc).read_text(encoding="utf-8").strip() == "from_b"
    else:
        sc_out = ora.value.fields["s2_cat_output"]
        assert isinstance(sc_out, abt.ListVal) and len(sc_out.items) == 2


_OV_NAMES = st.sampled_from(["a", "b", "c", "z"])
_OV_KEY = st.tuples(st.one_of(st.none(), st.integers(min_value=1, max_value=5)), _OV_NAMES)
_OV_LAYER = st.lists(
    st.tuples(_OV_KEY, st.dictionaries(st.sampled_from(["p", "q"]), st.integers(1, 20), min_size=1)),
    max_size=6,
    unique_by=lambda item: item[0],
)


def _legacy_layer(layer: list[tuple[tuple[int | None, str], dict[str, int]]]) -> OverrideLayer:
    span = diagnostics.SourceSpan("<test>", 1, 1)
    return tuple(
        LegacyStepOverride(
            idx, name, {k: InlineLiteral(v, span) for k, v in vals.items()}, {}, None, None, {}, (), span
        )
        for (idx, name), vals in layer
    )


def _oracle_apply_layers(
    step_ids: list[str],
    layers: tuple[list[tuple[tuple[int | None, str], dict[str, int]]], ...],
) -> tuple[list[dict[str, int]], int]:
    """Reference specification for layered `wic: steps:` overrides: bare < positional per layer, outer layers win."""
    state = [{"p": 0} for _ in step_ids]
    stale_notes = 0
    for layer in layers:
        matched: list[tuple[int, bool, dict[str, int]]] = []
        for (idx, name), vals in layer:
            if idx is None:
                if step_ids.count(name) == 1:
                    matched.append((step_ids.index(name), False, vals))
                else:
                    stale_notes += 1
            elif 1 <= idx <= len(step_ids) and step_ids[idx - 1] == name:
                matched.append((idx - 1, True, vals))
            else:
                stale_notes += 1
        for pos, _, vals in sorted(matched, key=lambda item: item[1]):
            state[pos].update(vals)
    return state, stale_notes


@pytest.mark.fast
@given(
    step_ids=st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, max_size=4),
    layer1=_OV_LAYER,
    layer2=_OV_LAYER,
)
def test_step_overrides_precedence_and_stale_notes(
    step_ids: list[str],
    layer1: list[tuple[tuple[int | None, str], dict[str, int]]],
    layer2: list[tuple[tuple[int | None, str], dict[str, int]]],
) -> None:
    """_apply_step_overrides obeys uniqueness, bare < positional order per layer, layer precedence, and stale notes."""
    span = diagnostics.SourceSpan("<test>", 1, 1)
    base_steps = tuple(
        LegacyStep(i, sid, sid, {"p": InlineLiteral(0, span)}, {}, (), "dotproduct", None, None, {}, span)
        for i, sid in enumerate(step_ids, start=1)
    )
    for layers in ((layer1,), (layer1, layer2)):
        diags: list[diagnostics.Diagnostic] = []
        out, _ = _apply_step_overrides(base_steps, tuple(_legacy_layer(l) for l in layers), diags)
        expected_state, expected_stale = _oracle_apply_layers(step_ids, layers)
        assert sum(1 for d in diags if d.severity is diagnostics.Severity.NOTE) == expected_stale
        for step, expected in zip(out, expected_state, strict=True):
            actual = {k: v.value for k, v in step.inputs.items() if isinstance(v, InlineLiteral)}
            assert actual == expected


@pytest.mark.fast
def test_legacy_opt_unwrap_dynamics_and_int_float_refusal(tmp_path: Path) -> None:
    """Legacy File?->File lowers to CaseExpr satisfying dynamics.py; Int->Float fails with E203."""
    res = driver.compile_workflow(_LEG_FIX / "opt_unwrap/opt_unwrap.wic", out_dir=tmp_path / "opt_out")
    assert res.ok and res.workflow is not None and res.root_path is not None
    validate_cwl(res.root_path)

    class _StubExec:
        def __init__(self, emit_some: bool) -> None:
            self._emit_some = emit_some

        def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
            del step_id
            if task.name == "prod_opt":
                v: abt.Val = (
                    abt.InjVal("Some", abt.FileVal("/tmp/a.txt", "a.txt", ""))
                    if self._emit_some
                    else abt.InjVal("Null", abt.UNIT_VAL)
                )
                return dynamics.Ok(abt.RecordVal((("maybe_f", v),)))
            assert isinstance(args["req_f"], abt.FileVal)
            return dynamics.Ok(abt.RecordVal((("done", abt.FileVal("/tmp/done.txt", "done.txt", "")),)))

    assert isinstance(dynamics.evaluate_workflow(res.workflow, {}, _StubExec(True)), dynamics.Ok)
    assert dynamics.evaluate_workflow(res.workflow, {}, _StubExec(False)) == dynamics.Fail(
        dynamics.EvalError("TYPE_MISMATCH")
    )

    num_res = driver.compile_workflow(_LEG_FIX / "bad_num/bad_num.wic")
    assert not num_res.ok and any(d.code is diagnostics.Code.E203 for d in num_res.diagnostics)


def _infer_policy(raw_pol: Mapping[str, Any]) -> legacy.InferencePolicy:
    return legacy.InferencePolicy(
        disabled=bool(raw_pol.get("disabled", False)),
        use_naming_conventions=bool(raw_pol.get("use_naming_conventions", True)),
        renaming_conventions=tuple(tuple(p) for p in raw_pol.get("renaming_conventions", ())),
        insert_steps_automatically=bool(raw_pol.get("insert_steps_automatically", False)),
        format_rules=tuple((str(k), str(v)) for k, v in (raw_pol.get("format_rules") or {}).items()),
        strict=bool(raw_pol.get("strict", False)),
    )


def _assert_infer_case(
    graph: LegacyGraph, diags: tuple[diagnostics.Diagnostic, ...], spec: Mapping[str, Any], label: str
) -> None:
    if "inserted" in spec:
        assert sum(1 for s in graph.steps if s.synthesized) == spec["inserted"], label
    if "edges" in spec:
        by_idx = {s.index: s for s in graph.steps}
        actual: dict[str, str] = {}
        for e in graph.inferred_edges:
            s_dst, s_src = by_idx[e.dst_index], by_idx[e.src_index]
            p_dst = next(p for p in s_dst.inputs if p.name == e.dst_port)
            p_src = next(p for p in s_src.outputs if p.name == e.src_port)
            chain = "".join(f"{name}~" for name, _ in p_src.leaf_steps)
            actual[f"{s_dst.step_id}@{s_dst.index}.{p_dst.origin_port}"] = (
                f"{s_src.step_id}@{s_src.index}.{chain}{p_src.origin_port}"
            )
        want = spec["edges"]
        if isinstance(want, Mapping) and "exact" in want:
            assert actual == (want["exact"] or {}), (label, actual, want["exact"])
        elif isinstance(want, Mapping):
            assert all(actual.get(k) == v for k, v in want.items()), (label, actual, want)
    if "diagnostics" in spec:
        want_diags = spec["diagnostics"]
        if not want_diags:
            assert not any(d.code is diagnostics.Code.E208 for d in diags), (label, diags)
        for wd in want_diags:
            if wd.get("code") in ("INFERENCE_GUESS", "INFERENCE_DUPLICATE"):
                sev = diagnostics.Severity.ERROR if wd.get("severity") == "error" else diagnostics.Severity.NOTE
                assert any(d.severity is sev and d.code is diagnostics.Code.E208 for d in diags), (label, diags)


@pytest.mark.fast
def test_legacy_inference_benchmark_suite(tmp_path: Path) -> None:
    """All 46 0.0.1 cases in tests/core/data/infer/ match expected edges, insertions, E208, and Kernel statics."""
    infer_root = _REPO_ROOT / "tests/core/data/infer"
    synth_dir = _LEG_FIX / "synth"
    yaml = YAML(typ="safe")
    checked = 0
    for suite_dir in sorted(p for p in infer_root.iterdir() if p.is_dir() and (p / "expected.yaml").exists()):
        suite_shared = tmp_path / f"shared_{suite_dir.name}"
        suite_shared.mkdir()
        for cwl in suite_dir.glob("*.cwl"):
            shutil.copy2(cwl, suite_shared / cwl.name)
        for case_name, spec in (yaml.load((suite_dir / "expected.yaml").read_text(encoding="utf-8")) or {}).items():
            wf_path = suite_dir / case_name / "workflow.wic"
            if not wf_path.exists() or case_name == "a_converter_written_in_wic":
                continue
            checked += 1
            pol = _infer_policy(spec.get("policy") or {})
            resolver = driver.CompositeResolver(
                base_dir=wf_path.parent, search_dirs=[wf_path.parent, suite_shared, synth_dir], legacy_policy=pol
            )
            lres = legacy.load_legacy_wic(
                wf_path.read_text(
                    encoding="utf-8"),
                str(wf_path),
                resolver,
                policy=pol,
                is_root=True)
            has_err = any(d.severity is diagnostics.Severity.ERROR for d in lres.diagnostics)
            assert has_err is bool(spec.get("refused", False)), (suite_dir.name, case_name, lres.diagnostics)
            if not has_err:
                assert lres.workflow is not None and statics.check_workflow(lres.workflow).ok and lres.graph is not None
                _assert_infer_case(lres.graph, lres.diagnostics, spec, f"{suite_dir.name}/{case_name}")
    assert checked == 46


def test_cookbook_001_compile_and_validate(tmp_path: Path) -> None:
    """Every cookbook workflow `.wic` compiles to standard CWL v1.2; standalone tool and ambiguous-infer fail cleanly."""
    cookbook_dir = _REPO_ROOT / "docs/cookbook"
    standalone_tools = {"tally_words.wic"}
    search_dirs = [_REPO_ROOT / "cwl_adapters", cookbook_dir]
    compiled = 0
    for wf in sorted(cookbook_dir.glob("*.wic")):
        res = driver.compile_workflow(wf, search_dirs=search_dirs, out_dir=tmp_path / wf.stem)
        if wf.name == "greeting_graph_inferred.wic":
            assert not res.ok and any(d.code is diagnostics.Code.E208 for d in res.diagnostics)
        elif wf.name in standalone_tools:
            assert not res.ok and any(d.code is diagnostics.Code.E102 for d in res.diagnostics)
        else:
            assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
            assert_no_proprietary_keys(res.artifact.files)
            validate_cwl(res.root_path)
            compiled += 1
    assert compiled >= 20


def _legacy_corpus_targets(axle: Path) -> list[Path]:
    targets: list[Path] = []
    if (iw := axle / "image-workflows/workflows").is_dir():
        targets.extend(sorted(iw.rglob("*.wic")))
    if (mm := axle / "mm-workflows/examples").is_dir():
        for rel in (
            "docking/molgan.wic", "docking/load_trained_molgan.wic", "docking/download_smiles_ligand_db.wic",
            "diffdock/run_diffdock.wic", "diffdock/run_diffdock_weekly.wic",
            "rescoring/docking_rescoring.wic", "rescoring/docking_rescoring_weekly.wic",
            "gromacs/setup.wic", "gromacs/npt.wic", "gromacs/stability.wic",
        ):
            if (cand := mm / rel).is_file():
                targets.append(cand)
    return targets


@pytest.mark.cwl_corpus
def test_legacy_corpus_gate(tmp_path: Path) -> None:
    """Compile and cwltool-validate image-workflows and standalone/MD mm-workflows through doors/legacy."""
    axle = checkouts_root()
    targets = _legacy_corpus_targets(axle)
    if not targets:
        pytest.skip("Sibling image-workflows / mm-workflows repos not checked out")
    search_dirs = [
        _REPO_ROOT / "cwl_adapters",
        axle / "image-workflows/cwl_adapters",
        axle / "image-workflows/workflows",
        axle / "biobb_adapters/biobb_adapters",
        axle / "mm-workflows/cwl_adapters",
        axle / "mm-workflows/examples",
    ]
    policy = legacy.InferencePolicy(
        insert_steps_automatically=True,
        format_rules=(
            ("edam:format_3881", "continue"), ("edam:format_3987", "continue"),
            ("edam:format_3878", "break"), ("edam:format_2033", "break"),
        ),
    )
    for wf in targets:
        res = driver.compile_workflow(
            wf, search_dirs=search_dirs, namespace_dirs={"gpu": [axle / "mm-workflows/gpu"]},
            legacy_policy=policy, out_dir=tmp_path / wf.stem,
        )
        assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
        assert_no_proprietary_keys(res.artifact.files)
        validate_cwl(res.root_path)


@pytest.mark.fast
def test_a_sidecar_stays_on_the_legacy_load_and_a_non_cwltool_run_refuses_it(tmp_path: Path) -> None:
    """A `cwl_subinterpreter` step loads onto the legacy load result and a non-cwltool run is E404."""
    path = _write(
        tmp_path / "watch.wic",
        "steps:\n  - id: cwl_subinterpreter\n    in: {cachedir: !ii /tmp/cache}\n",
    )
    loaded = driver.load(path)
    assert isinstance(loaded.kernel, abt.Workflow)
    assert len(loaded.declarations) == 1
    assert getattr(loaded.declarations[0], "step_id") == "cwl_subinterpreter"
    with pytest.raises(diagnostics.SophiosError) as raised:
        asyncio.run(Workflow.load(path).run_async(runner=Toil()))
    assert [d.code for d in raised.value.diagnostics] == [diagnostics.Code.E404]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_legacy_subworkflow_defaults_and_exported_anchors(tmp_path: Path) -> None:
    """Child default/optional inputs stay optional (#1) and explicit outputs still export `!&` anchors (#5)."""
    _write(
        tmp_path / "echo_val.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [sh, -c]\n"
        "arguments: ['printf \"%s\" \"$1\" > out.txt', sh, $(inputs.msg)]\n"
        "inputs:\n  msg: {type: string}\n"
        "outputs:\n  out_file: {type: File, outputBinding: {glob: out.txt}}\n",
    )
    _write(
        tmp_path / "sub.wic",
        "inputs:\n  msg: {type: string, default: from_default}\n  unused_opt: string?\n"
        "outputs:\n  declared_out: {type: File, outputSource: echo_val/out_file}\n"
        "steps:\n  - id: echo_val\n    in: {msg: ~msg}\n    out: [out_file: !& secret]\n",
    )
    parent = _write(
        tmp_path / "parent.wic",
        "steps:\n  - id: sub\n  - id: cat\n    in: {file: !* secret}\n",
    )
    res = driver.compile_workflow(parent, search_dirs=[tmp_path, _LEG_FIX / "unix_tools"], out_dir=tmp_path / "out")
    assert res.ok and res.workflow is not None and res.root_path is not None, res.diagnostics
    assert res.workflow.inputs == ()
    validate_cwl(res.root_path)
    if HAS_CWLTOOL:
        ora = assert_one_way_conformance(CWL_ADAPTER, res.workflow, {}, tmp_path / "run")
        assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
        out_f = ora.value.fields["s2_cat_output"]
        assert isinstance(out_f, abt.FileVal) and Path(out_f.loc).read_text(encoding="utf-8") == "from_default"


@pytest.mark.fast
def test_legacy_scatter_order_and_list_step_refs(tmp_path: Path) -> None:
    """`scatter:` order overrides tool port order (#2) and list literals resolve/validate StepPortRef (#8)."""
    _write(
        tmp_path / "pair.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "inputs:\n  a: string\n  b: string\noutputs:\n  out: {type: string, outputBinding: {outputEval: ok}}\n",
    )
    _write(
        tmp_path / "join_list.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "inputs:\n  items: string[]\noutputs:\n  joined: {type: string, outputBinding: {outputEval: ok}}\n",
    )

    class _EvalStub:
        def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
            del step_id
            if task.name == "pair":
                a, b = args["a"], args["b"]
                assert isinstance(a, abt.StringVal) and isinstance(b, abt.StringVal)
                return dynamics.Ok(abt.RecordVal((("out", abt.StringVal(f"{a.value}:{b.value}")),)))
            items = args["items"]
            assert isinstance(items, abt.ListVal)
            joined = ",".join(it.value for it in items.items if isinstance(it, abt.StringVal))
            return dynamics.Ok(abt.RecordVal((("joined", abt.StringVal(joined)),)))

    for method, expected in (
        ("nested_crossproduct", [["A1:B1", "A2:B1", "A3:B1"], ["A1:B2", "A2:B2", "A3:B2"]]),
        ("flat_crossproduct", ["A1:B1", "A2:B1", "A3:B1", "A1:B2", "A2:B2", "A3:B2"]),
    ):
        wf_p = _write(
            tmp_path / f"sc_{method}.wic",
            f"steps:\n  - id: pair\n    scatter: [b, a]\n    scatterMethod: {method}\n"
            "    in:\n      a: !ii [A1, A2, A3]\n      b: !ii [B1, B2]\n",
        )
        res = driver.compile_workflow(wf_p, search_dirs=[tmp_path])
        assert res.ok and res.workflow is not None, res.diagnostics
        ev = dynamics.evaluate_workflow(res.workflow, {}, _EvalStub())
        assert isinstance(ev, dynamics.Ok) and isinstance(ev.value, abt.RecordVal)
        out = ev.value.fields["s1_pair_out"]
        assert isinstance(out, abt.ListVal)
        got: Any
        if method == "nested_crossproduct":
            got = [[x.value for x in row.items if isinstance(x, abt.StringVal)]
                   for row in out.items if isinstance(row, abt.ListVal)]
        else:
            got = [x.value for x in out.items if isinstance(x, abt.StringVal)]
        assert got == expected

    good_list = _write(
        tmp_path / "list_ref.wic",
        "steps:\n  - id: pair\n    in: {a: !ii X, b: !ii Y}\n"
        "  - id: join_list\n    in: {items: [!ii head, pair/out]}\n",
    )
    gres = driver.compile_workflow(good_list, search_dirs=[tmp_path])
    assert gres.ok and gres.workflow is not None, gres.diagnostics
    gev = dynamics.evaluate_workflow(gres.workflow, {}, _EvalStub())
    assert isinstance(gev, dynamics.Ok) and isinstance(gev.value, abt.RecordVal)
    assert gev.value.fields["s2_join_list_joined"] == abt.StringVal("head,X:Y")

    bad_list = _write(tmp_path / "bad_list_ref.wic",
                      "steps:\n  - id: join_list\n    in: {items: [!ii head, missing/out]}\n")
    bres = driver.compile_workflow(bad_list, search_dirs=[tmp_path])
    assert not bres.ok and any(d.code is diagnostics.Code.E201 for d in bres.diagnostics)


def test_legacy_file_literals_union_affinity_and_defaults(tmp_path: Path) -> None:
    """File dict/relative literals run (#3), union prefers String over File (#6), composite defaults keep types (#7)."""
    data = _write(tmp_path / "data.txt", "hello-file")
    _write(
        tmp_path / "cat_many.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [cat]\n"
        "inputs:\n  files: {type: 'File[]', inputBinding: {position: 1}}\n"
        "outputs:\n  output: {type: stdout}\nstdout: out.txt\n",
    )
    wf_files = _write(
        tmp_path / "files.wic",
        "steps:\n  - id: cat_many\n    in:\n      files:\n"
        f"        - !ii data.txt\n        - !ii {data.as_posix()}\n        - !ii {{class: File, path: data.txt}}\n",
    )
    fres = driver.compile_workflow(wf_files, search_dirs=[tmp_path], out_dir=tmp_path / "files_out")
    assert fres.ok and fres.workflow is not None and fres.root_path is not None, fres.diagnostics
    validate_cwl(fres.root_path)
    if HAS_CWLTOOL:
        ora = assert_one_way_conformance(CWL_ADAPTER, fres.workflow, {}, tmp_path / "files_run")
        assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
        out_f = ora.value.fields["s1_cat_many_output"]
        assert isinstance(out_f, abt.FileVal) and Path(out_f.loc).read_text(encoding="utf-8") == "hello-file" * 3

    _write(
        tmp_path / "union_tool.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo, ok]\n"
        "inputs:\n  v: [File, string]\noutputs:\n  out: {type: stdout}\nstdout: out.txt\n",
    )
    wf_union = _write(
        tmp_path / "union.wic",
        "inputs:\n  tags: {type: 'string[]', default: [a, b]}\n  note: {type: string?, default: hi}\n"
        "steps:\n  - id: union_tool\n    in: {v: !ii plain_text}\n"
        "  - id: union_tool\n    in: {v: !ii {class: File, path: data.txt}}\n",
    )
    ures = driver.compile_workflow(wf_union, search_dirs=[tmp_path], out_dir=tmp_path / "union_out")
    assert ures.ok and ures.workflow is not None and ures.root_path is not None, ures.diagnostics
    validate_cwl(ures.root_path)
    in_map = {p.name: p for p in ures.workflow.inputs}
    assert in_map["tags"].default == abt.ListVal((abt.StringVal("a"), abt.StringVal("b")))
    assert in_map["note"].default == abt.InjVal("Some", abt.StringVal("hi"))
    s1_call = ures.workflow.bindings[0].expr
    s2_call = ures.workflow.bindings[1].expr
    assert isinstance(s1_call, abt.CallExpr) and isinstance(s2_call, abt.CallExpr)
    s1_lit = dict(s1_call.args)["v"]
    s2_lit = dict(s2_call.args)["v"]
    assert isinstance(s1_lit, abt.Lit) and isinstance(s1_lit.value, abt.InjVal)
    assert s1_lit.value.payload == abt.StringVal("plain_text")
    assert isinstance(s2_lit, abt.Lit) and isinstance(s2_lit.value, abt.InjVal)
    assert isinstance(s2_lit.value.payload, abt.FileVal) and Path(s2_lit.value.payload.loc) == data.resolve()


@pytest.mark.fast
def test_v02_no_recursive_shadow_and_legacy_diagnostics(tmp_path: Path) -> None:
    """0.2.0 never shadows std/ with nested files (#4); cwl_subinterpreter & wic008/011/026/028 handled (#9)."""
    _write(
        tmp_path / "vendor/deep/cat.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "inputs:\n  only_in_vendor: string\noutputs:\n  x: {type: string, outputBinding: {outputEval: ok}}\n",
    )
    v02 = _write(
        tmp_path / "caller.wic",
        "workflow: caller\ninputs:\n  f: File\n"
        "steps:\n  c:\n    run: cat\n    in: {file: !* f}\noutputs:\n  out: c.stdout\n",
    )
    v02_res = driver.compile_workflow(v02, search_dirs=[tmp_path])
    assert v02_res.ok and v02_res.workflow is not None, v02_res.diagnostics

    _write(
        tmp_path / "rt_child.wic",
        "steps:\n  - id: cwl_subinterpreter\n    in: {cachedir: !ii /tmp/cache}\n  - id: cat\n",
    )
    rt_root = _write(
        tmp_path / "rt_root.wic",
        "steps:\n  - id: cwl_subinterpreter\n    in: {root_flag: !ii true}\n  - id: rt_child\n",
    )
    rt_res = driver.compile_workflow(rt_root, search_dirs=[tmp_path, _LEG_FIX / "unix_tools"])
    assert rt_res.ok and rt_res.workflow is not None, rt_res.diagnostics
    loaded = driver.load(rt_root, search_dirs=[tmp_path, _LEG_FIX / "unix_tools"])
    assert len(loaded.declarations) == 2
    assert {getattr(d, "workflow") for d in loaded.declarations} == {"rt_root", "rt_child"}

    err_cases = (
        ("wic011.wic", "steps:\n  - id: cat\n    in: {file: ~undeclared}\n", diagnostics.Code.E201),
        ("wic026.wic",
         "steps:\n  - id: cat\n    out: [output: !& dup]\n  - id: cat\n    out: [output: !& dup]\n", diagnostics.Code.E202),
        ("wic028.wic", "steps:\n  - id: cat\n    out: [no_such_port: !& a]\n", diagnostics.Code.E201),
        ("wic008.wic",
         "wic:\n  steps:\n    (bad, cat):\n      in: {x: !ii 1}\nsteps:\n  - id: cat\n", diagnostics.Code.E102),
    )
    for fname, body, code in err_cases:
        p = _write(tmp_path / fname, body)
        r = driver.compile_workflow(p, search_dirs=[_LEG_FIX / "unix_tools"])
        assert not r.ok and any(d.code is code for d in r.diagnostics), (fname, r.diagnostics)


@pytest.mark.fast
def test_legacy_enum_validation_plain_step_overrides_and_list_ports(tmp_path: Path) -> None:
    """Invalid enum fails E203; plain step-id/empty wic: steps: and list-form inputs/outputs compile."""
    _write(
        tmp_path / "enum_tool.cwl",
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "inputs:\n  mode: {type: {type: enum, symbols: [p, q]}}\n"
        "outputs:\n  out: {type: stdout}\nstdout: out.txt\n",
    )
    bad_enum = _write(tmp_path / "bad_enum.wic", "steps:\n  - id: enum_tool\n    in: {mode: !ii zzz}\n")
    bres = driver.compile_workflow(bad_enum, search_dirs=[tmp_path])
    assert not bres.ok and any(d.code is diagnostics.Code.E203 for d in bres.diagnostics)

    bad_def = _write(
        tmp_path / "bad_enum_def.wic",
        "inputs:\n  m: {type: {type: enum, symbols: [p, q]}, default: zzz}\n"
        "steps:\n  - id: enum_tool\n    in: {mode: m}\n",
    )
    bdres = driver.compile_workflow(bad_def, search_dirs=[tmp_path])
    assert not bdres.ok and any(d.code is diagnostics.Code.E203 for d in bdres.diagnostics)

    plain_ov = _write(
        tmp_path / "plain_ov.wic",
        "wic:\n  steps:\n    (1, enum_tool):\n      in: {mode: !ii p}\n    enum_tool:\n      in: {mode: !ii q}\n"
        "steps:\n  - id: enum_tool\n    in: {mode: !ii q}\n",
    )
    pres = driver.compile_workflow(plain_ov, search_dirs=[tmp_path])
    assert pres.ok and pres.workflow is not None, pres.diagnostics
    call_expr = pres.workflow.bindings[0].expr
    assert isinstance(call_expr, abt.CallExpr)
    mode_lit = dict(call_expr.args)["mode"]
    assert isinstance(mode_lit, abt.Lit) and mode_lit.value == abt.InjVal("p", abt.UNIT_VAL)

    ambig_ov = _write(
        tmp_path / "ambig_ov.wic",
        "wic:\n  steps:\n    enum_tool:\n      in: {mode: !ii q}\n    (2, enum_tool):\n"
        "steps:\n  - id: enum_tool\n    in: {mode: !ii p}\n  - id: enum_tool\n    in: {mode: !ii p}\n",
    )
    ares = driver.compile_workflow(ambig_ov, search_dirs=[tmp_path])
    assert ares.ok and ares.workflow is not None, ares.diagnostics
    assert any(d.severity is diagnostics.Severity.NOTE for d in ares.diagnostics)
    for b in ares.workflow.bindings:
        assert isinstance(b.expr, abt.CallExpr)
        lit = dict(b.expr.args)["mode"]
        assert isinstance(lit, abt.Lit) and lit.value == abt.InjVal("p", abt.UNIT_VAL)

    list_ports = _write(
        tmp_path / "list_ports.wic",
        "inputs:\n  - id: m\n    type: {type: enum, symbols: [p, q]}\n"
        "outputs:\n  - id: final_out\n    type: File\n    outputSource: enum_tool/out\n"
        "steps:\n  - id: enum_tool\n    in: {mode: m}\n",
    )
    lres = driver.compile_workflow(list_ports, search_dirs=[tmp_path], out_dir=tmp_path / "list_out")
    assert lres.ok and lres.workflow is not None and lres.root_path is not None, lres.diagnostics
    assert [p.name for p in lres.workflow.inputs] == ["m"]
    assert [n for n, _ in lres.workflow.outputs] == ["final_out"]
    validate_cwl(lres.root_path)
