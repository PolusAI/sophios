"""Hypothesis properties and fixture tests for `driver.draw_workflow`, `sophios` CLI subcommands, and `--inputs`."""
from dataclasses import dataclass
from pathlib import Path
import re
import shutil

from hypothesis import given, strategies as st
import pytest
from ruamel.yaml import YAML

from sophios import cli, diagnostics, driver
from sophios.doors.nextflow import has_nextflow_jvm
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout, text, types
from sophios.api.python.legacy import (
    CommandLineTool,
    Input as LegacyInput,
    Inputs as LegacyInputs,
    Output as LegacyOutput,
    Outputs as LegacyOutputs,
    cwl,
)
from sophios.driver import GraphOptions, draw_workflow
from sophios.kernel import abt, types as ktypes
from sophios.surface import wic

from core.budgets import COMPILED, FAST
from core.cases import printed
from core.helpers import ADAPTERS, REPO_ROOT, run_cli, search_config

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SURFACE_FIXTURES = Path(__file__).resolve().parents[1] / "surface" / "fixtures"
_NODE_DEF_RE = re.compile(r'^\s*(?:"([^"]+)"|([A-Za-z0-9_~]+))\s*\[.*shape=box', re.MULTILINE)
_CLUSTER_RE = re.compile(r'^\s*subgraph\s+"?cluster_', re.MULTILINE)


@dataclass(frozen=True, slots=True)
class _InferredOrigin:
    inferred_ports: frozenset[str]


def _echo_task(name: str) -> abt.Task:
    t_in = Inputs(msg=types.String)
    return Tool(
        name,
        inputs=t_in,
        outputs=Outputs(out=text(stdout)),
        command=["echo", t_in.msg],
    ).to_kernel()


def _nested_chain_workflow(depth: int, width: int, *, mark_inferred: bool) -> abt.Workflow:
    task = _echo_task("leaf_tool")
    leaf_binds: list[abt.Binding] = []
    prev_expr: abt.Expr = abt.Var("in_msg")
    for idx in range(width):
        svar = f"_s{idx}"
        pvar = f"_p{idx}"
        origin = _InferredOrigin(frozenset({"msg"})) if (mark_inferred and idx > 0) else None
        leaf_binds.append(
            abt.Binding(
                svar,
                abt.CallExpr(task, (("msg", prev_expr),)),
                abt.StepMeta(f"step_{idx}", origin=origin, title=f"Step {idx}"),
            )
        )
        leaf_binds.append(abt.Binding(pvar, abt.FieldExpr(abt.Var(svar), "out"), abt.StepMeta(pvar)))
        prev_expr = abt.Var(pvar)
    curr = abt.Workflow(
        "wf_0",
        (abt.PortDecl("in_msg", ktypes.STRING),),
        tuple(leaf_binds),
        (("out_msg", prev_expr),),
        title="Level 0",
    )
    for lvl in range(1, depth + 1):
        cvar = f"_c{lvl}"
        ovar = f"_o{lvl}"
        pre_var = f"_pre{lvl}"
        pre_out = f"_pre_out{lvl}"
        binds = (
            abt.Binding(
                pre_var,
                abt.CallExpr(task, (("msg", abt.Var("in_msg")),)),
                abt.StepMeta(f"prep_{lvl}", title=f"Prep {lvl}"),
            ),
            abt.Binding(pre_out, abt.FieldExpr(abt.Var(pre_var), "out"), abt.StepMeta(pre_out)),
            abt.Binding(
                cvar,
                abt.CallExpr(curr, (("in_msg", abt.Var(pre_out)),)),
                abt.StepMeta(f"sub_{lvl}", title=f"Sub {lvl}"),
            ),
            abt.Binding(ovar, abt.FieldExpr(abt.Var(cvar), "out_msg"), abt.StepMeta(ovar)),
        )
        curr = abt.Workflow(
            f"wf_{lvl}",
            (abt.PortDecl("in_msg", ktypes.STRING),),
            binds,
            (("out_msg", abt.Var(ovar)),),
            title=f"Level {lvl}",
        )
    return curr


@pytest.mark.fast
@FAST
@given(
    depth=st.integers(min_value=0, max_value=3),
    width=st.integers(min_value=1, max_value=4),
    inline_depth=st.integers(min_value=0, max_value=4),
    dark_theme=st.booleans(),
    label_edges=st.booleans(),
    label_stepname=st.booleans(),
    mark_inferred=st.booleans(),
)
def test_draw_workflow_never_emits_duplicate_step_boxes(
    depth: int,
    width: int,
    inline_depth: int,
    dark_theme: bool,
    label_edges: bool,
    label_stepname: bool,
    mark_inferred: bool,
) -> None:
    """`draw_workflow` emits every step box once and respects `inline_depth` and inferred-edge coloring."""
    wf = _nested_chain_workflow(depth, width, mark_inferred=mark_inferred)
    opts = GraphOptions(
        dark_theme=dark_theme,
        label_edges=label_edges,
        label_stepname=label_stepname,
        inline_depth=inline_depth,
    )
    dot = draw_workflow(wf, options=opts).source
    defined_nodes = [m.group(1) or m.group(2) for m in _NODE_DEF_RE.finditer(dot)]
    assert len(defined_nodes) == len(set(defined_nodes)), dot

    clusters = _CLUSTER_RE.findall(dot)
    expected_clusters = 1 + min(depth, inline_depth)
    assert len(clusters) == expected_clusters

    if depth == 0:
        expected_boxes = width
    elif inline_depth < depth:
        expected_boxes = inline_depth + 2
    else:
        expected_boxes = depth + width
    assert len(defined_nodes) == expected_boxes

    inferred_col = "white" if dark_theme else "black"
    explicit_col = "lightskyblue" if dark_theme else "blue"
    if width > 1 and (depth == 0 or inline_depth >= depth):
        expected_edge_col = inferred_col if mark_inferred else explicit_col
        assert f"color={expected_edge_col}" in dot


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_cli_graphviz_writes_artifacts_and_emits_e402_note_without_dot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`sophios draw` writes `.wic.gv`/`.png`/`.svg` when `dot` is available, and an `E402` note when `dot` is absent."""
    wf_path = tmp_path / "hello.wic"
    search_config(tmp_path, [ADAPTERS])
    inp = Inputs(msg=types.String(default="hi"))
    echo = Step("echo", Tool.load(ADAPTERS / "echo.cwl")).bind(message=inp.msg)
    wf = Workflow("hello", inputs=inp, steps=[echo], outputs=Outputs(out=echo.outputs.stdout))
    wf.write(wf_path)

    if shutil.which("dot"):
        out_with_dot = tmp_path / "with_dot"
        assert run_cli(monkeypatch, "draw", wf_path, "-o", out_with_dot) in (0, None)
        assert (out_with_dot / "hello.wic.gv").is_file()
        assert (out_with_dot / "hello.wic.gv.png").is_file()
        assert (out_with_dot / "hello.svg").is_file()

    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda cmd: None if cmd == "dot" else real_which(cmd))
    capsys.readouterr()
    out_no_dot = tmp_path / "no_dot"
    assert run_cli(monkeypatch, "draw", wf_path, "--diagnostics", "json", "-o", out_no_dot) in (0, None)
    assert (out_no_dot / "hello.wic.gv").is_file()
    notes = printed(capsys.readouterr().err)
    assert [(n["code"], n["severity"]) for n in notes] == [(diagnostics.Code.E402.name, "note")]


@pytest.mark.fast
@COMPILED
@given(
    tool_idx=st.integers(min_value=1, max_value=50),
    flag_default=st.booleans(),
)
def test_sophios_import_roundtrips_emitted_cwl_tools(
    tool_idx: int,
    flag_default: bool,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """`sophios import` lifts any emitted CWL CommandLineTool back into parseable, compilable 0.2.0 `.wic`."""
    work = tmp_path_factory.mktemp("import_prop")
    clt = (
        CommandLineTool(
            f"tool_{tool_idx}",
            LegacyInputs(
                verbose=LegacyInput(cwl.boolean, default=flag_default, prefix="-v", position=1),
                msg=LegacyInput(cwl.string, position=2),
            ),
            LegacyOutputs(out=LegacyOutput.stdout()),
        )
        .base_command("echo")
        .stdout("out.txt")
    )
    cwl_path = clt.write_cwl(work / "emitted.cwl")

    out_wic = work / "lifted.wic"
    with pytest.MonkeyPatch.context() as mp:
        assert run_cli(mp, "import", cwl_path, "-o", out_wic) in (0, None)
    parsed, pdiags = wic.parse_wic(out_wic.read_text(encoding="utf-8"), path=str(out_wic))
    assert not pdiags and isinstance(parsed, wic.ToolWicDoc)
    reloaded = Tool.load(out_wic)
    wf_in = Inputs(msg=types.String(default="hello"))
    check_wf = Workflow("check", inputs=wf_in, steps=[Step("s1", reloaded).bind(msg=wf_in.msg)])
    assert check_wf.compile(target="cwl").ok


@pytest.mark.fast
@pytest.mark.parametrize(
    ("source_path", "frag", "expect_kind"),
    [
        (SURFACE_FIXTURES / "echo_tag.cwl", "", wic.ToolWicDoc),
        pytest.param(
            SURFACE_FIXTURES / "upper_proc.nf",
            "#UPPER",
            wic.ToolWicDoc,
            marks=pytest.mark.nextflow,
        ),
        (SURFACE_FIXTURES / "legacy_titled.wic", "", wic.WorkflowWicDoc),
    ],
)
def test_sophios_import_lifts_cwl_nextflow_and_legacy_wic(
    source_path: Path,
    frag: str,
    expect_kind: type[wic.WicDoc],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sophios import` lifts `.cwl`, `.nf#PROC`, and `0.0.1` `.wic` sources, named with a folder in front."""
    if frag == "#UPPER" and not has_nextflow_jvm():
        pytest.skip("Java 17+ and Nextflow 26+ required")
    out_dest = tmp_path / "out" if expect_kind is wic.WorkflowWicDoc else tmp_path / "lifted.wic"
    monkeypatch.chdir(source_path.parents[1])
    rc = run_cli(monkeypatch, "import", f"{source_path.parent.name}/{source_path.name}{frag}", "-o", out_dest)
    assert rc in (0, None)
    target_wic = out_dest / "legacy_titled.wic" if expect_kind is wic.WorkflowWicDoc else out_dest
    doc, diags = wic.parse_wic(target_wic.read_text(encoding="utf-8"), path=str(target_wic))
    assert not diags and isinstance(doc, expect_kind)
    if isinstance(doc, wic.WorkflowWicDoc):
        assert doc.data["workflow"] == "legacy_titled"
        res = driver.compile_workflow(target_wic, target="cwl", search_dirs=(out_dest,))
        assert res.ok, res.diagnostics


@pytest.mark.fast
def test_sophios_import_refuses_opaque_cwl_with_e301_unless_scaffold_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`sophios import` refuses opaque JS CWL with `E301` by default and emits an editable `script:` under `--scaffold`."""
    opaque = FIXTURES / "opaque_js.cwl"
    capsys.readouterr()
    rc = run_cli(monkeypatch, "import", opaque, "-o", tmp_path / "refused.wic", "--diagnostics", "json")
    assert rc == 1
    errs = printed(capsys.readouterr().err)
    assert [e["code"] for e in errs] == [diagnostics.Code.E301.name]

    scaffold_path = tmp_path / "scaffolded.wic"
    rc_ok = run_cli(monkeypatch, "import", opaque, "--scaffold", "-o", scaffold_path)
    assert rc_ok in (0, None)
    text = scaffold_path.read_text(encoding="utf-8")
    doc, diags = wic.parse_wic(text, path=str(scaffold_path))
    assert not diags and isinstance(doc, wic.ToolWicDoc)
    assert "script:" in text


@pytest.mark.fast
def test_a_legacy_cwl_subinterpreter_step_is_refused_with_e301(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`sophios import` and `Workflow.load` refuse removed legacy `cwl_subinterpreter` steps with `E301`."""
    search_config(tmp_path, [ADAPTERS])
    legacy_watched = tmp_path / "legacy_watched.wic"
    legacy_watched.write_text(
        "steps:\n"
        "- id: touch\n"
        "  in: {filename: !ii greeting.txt}\n"
        "- id: cwl_subinterpreter\n"
        "  in: {file_pattern: !ii greeting.txt, cwl_tool: !ii cat, max_times: !ii 3, config: !ii {in: {file: greeting.txt}}}\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    rc = run_cli(monkeypatch, "import", legacy_watched, "-o", tmp_path / "watched.wic", "--diagnostics", "json")
    assert rc == 1
    refused_cli = [(e["code"], e["locator"]["step_id"]) for e in printed(capsys.readouterr().err)]
    assert refused_cli == [(diagnostics.Code.E301.name, "cwl_subinterpreter")]
    assert not (tmp_path / "watched.wic").exists()
    with pytest.raises(diagnostics.SophiosError) as refused:
        Workflow.load(legacy_watched, search_dirs=[ADAPTERS])
    refused_api = [(d.code, d.locator.step_id if d.locator else None) for d in refused.value.diagnostics]
    assert refused_api == [(diagnostics.Code.E301, "cwl_subinterpreter")]


@pytest.mark.fast
def test_cli_inputs_file_resolves_relative_paths_against_inputs_file_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative `File` and `Dir` paths in `-i/--inputs` resolve against the job YAML's parent directory."""
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    wf_file = wf_dir / "file_reader.wic"
    shutil.copyfile(FIXTURES / "file_reader.wic", wf_file)
    search_config(wf_dir, [ADAPTERS])

    job_dir = tmp_path / "jobs" / "nested"
    (job_dir / "sub").mkdir(parents=True)
    data_file = job_dir / "sub" / "sample.txt"
    data_file.write_text("payload\n", encoding="utf-8")
    folder_dir = job_dir / "sub_dir"
    folder_dir.mkdir()

    job_yaml = job_dir / "job.yml"
    job_yaml.write_text(
        "data:\n  class: File\n  path: sub/sample.txt\nfolder:\n  class: Directory\n  path: sub_dir\n",
        encoding="utf-8",
    )

    elsewhere = tmp_path / "cwd_elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    out_base = tmp_path / "built"
    assert run_cli(monkeypatch, "compile", wf_file, "-i", job_yaml, "-o", out_base) in (0, None)
    emitted_job = YAML(typ="safe").load((out_base / "file_reader_inputs.yml").read_text(encoding="utf-8"))
    assert emitted_job["data"]["class"] == "File" and Path(emitted_job["data"]["path"]).resolve() == data_file.resolve()
    assert emitted_job["folder"]["class"] == "Directory" and Path(
        emitted_job["folder"]["path"]).resolve() == folder_dir.resolve()


@pytest.mark.fast
def test_cli_subcommand_grammar_and_target_guards() -> None:
    """Subcommands, `--` runner passthrough, `--infer`/legacy flags, and CWL-only target guards work cleanly."""
    args, extra = cli.parse_argv(["run", "w.wic", "-t", "nextflow", "-i", "job.yml", "--", "-resume"])
    assert (args.command, args.target, args.inputs, extra) == ("run", "nextflow", "job.yml", ["-resume"])

    inf_args, _ = cli.parse_argv(
        ["compile", "w.wic", "--infer", "strict", "--no_inference_naming_conventions", "--insert_steps_automatically"]
    )
    pol = cli.legacy_policy_from_args(inf_args)
    assert (pol.disabled, pol.strict, pol.use_naming_conventions,
            pol.insert_steps_automatically) == (False, True, False, True)

    for bad in (
        ["compile", "w.wic", "--", "-resume"],
        ["run", "w.wic", "-t", "nextflow", "--inline"],
        ["run", "w.wic", "-t", "nextflow", "--no-engine-check"],
        ["check", "w.wic", "-t", "nextflow", "--runner", "toil-cwl-runner"],
    ):
        with pytest.raises(SystemExit) as exited:
            cli.parse_argv(bad)
        assert exited.value.code == 2
