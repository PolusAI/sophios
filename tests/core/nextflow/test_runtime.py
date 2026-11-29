"""Source-to-runtime conformance under installed, pinned Nextflow."""


from functools import partial
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from hypothesis import example, given, strategies as st
import pytest

from sophios.api.python.tool_builder import CommandLineTool, Input, Inputs, Output, Outputs, cwl
from sophios.ir.backdoor import AppliedView
from sophios.nextflow.backdoor import assemble, service
from sophios.api.python.workflow import Step, Workflow

from ..budgets import budget
from ..cases import DATA
from ..helpers import (
    cwltool_outputs, nextflow_applied, observed, python_process, run_pipeline, run_service, search_config,
    supported_workflow,
)
from .testkit import assert_succeeded


def _sophios_cli(home: Path, workflow: Path, cwl_dir: Path, *flags: str, cwd: Path | None = None,
                 timeout: int = 90) -> "subprocess.CompletedProcess[str]":
    """`python -m sophios.main` on a workflow, finding tools in `cwl_dir` and workflows in `home`."""
    search_config(home / "sophios.toml", [cwl_dir], [home], renaming_conventions=[], inference_rules={})
    return python_process("-m", "sophios.main", "--yaml", workflow, *flags,
                          cwd=cwd or home, capture_output=True, timeout=timeout)


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.serial
def test_a_containerized_command_runs_after_its_images_entrypoint(tmp_path: Path) -> None:
    """CWL gives the command to the container as its arguments, so the image's ENTRYPOINT runs first; a tool with no
    DockerRequirement runs on the host in the same workflow."""
    image = "sophios-nextflow-entrypoint:test"
    context = tmp_path / "image"
    context.mkdir()
    (context / "Dockerfile").write_text(
        'FROM debian:bookworm-slim\nENTRYPOINT ["/bin/echo", "from the entrypoint"]\n', encoding="utf-8"
    )
    built = subprocess.run(["docker", "build", "-q", "-t", image, str(context)], capture_output=True, text=True,
                           timeout=300, check=False)
    assert built.returncode == 0, built.stderr

    def words(name: str, *base_command: str) -> CommandLineTool:
        tool_ = CommandLineTool(name, Inputs(), Outputs(out=Output(cwl.file, glob="out.txt"))).stdout("out.txt")
        return (tool_.base_command(*base_command) if base_command else tool_).argument("an argument", position=1)

    #: Prints where it runs; a tool without a DockerRequirement runs on the host beside the container ones.
    on_host = (CommandLineTool("on_host", Inputs(), Outputs(place=Output(cwl.file, glob="place.txt")))
               .base_command("sh", "-c", "test -e /.dockerenv && echo container || echo host").stdout("place.txt"))
    steps = [
        Step(words("no_base_command").docker(image), step_name="no_base_command"),
        Step(words("base_command", "printf").docker(image), step_name="base_command"),
        Step(on_host, step_name="on_host"),
    ]
    workflow = Workflow(steps, "nextflow_entrypoint")
    for step in steps[:2]:
        setattr(workflow.outputs, step.process_name, step.outputs.out)
    workflow.outputs.on_host = steps[2].outputs.place
    applied = nextflow_applied(workflow, tmp_path)
    assert isinstance(applied, AppliedView), applied
    result = run_pipeline(assemble(applied, "docker"), tmp_path / "pipeline")
    assert result.returncode == 0, result.stdout + result.stderr
    work = tmp_path / "pipeline" / "work"
    assert sorted(path.read_text(encoding="utf-8") for path in work.rglob("out.txt")) == [
        "from the entrypoint an argument\n", "from the entrypoint printf an argument\n",
    ]
    assert [path.read_text(encoding="utf-8") for path in work.rglob("place.txt")] == ["host\n"]


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.serial
@pytest.mark.needs_cwltool
def test_a_directory_input_in_a_container_is_the_folder_as_cwltool_mounts_it(tmp_path: Path) -> None:
    """In a container a Directory input, alone or in a list, is a folder and not a link to one, as cwltool mounts it:
    a command that does not follow a link it is given sees what it sees under cwltool."""
    import cwltool.main

    folder = tmp_path / "folder"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("a", encoding="utf-8")
    (folder / "sub" / "b.txt").write_text("b", encoding="utf-8")
    script = 'for d; do find "$d" -type f | wc -l | tr -d " "; test -L "$d" && echo link || echo folder; done'
    inputs = Inputs(one=Input(cwl.directory, position=1), many=Input(cwl.array(cwl.directory), position=2))
    tool = (CommandLineTool("walk", inputs, Outputs(out=Output(cwl.file, glob="out.txt")))
            .base_command("sh", "-c", script, "sh").stdout("out.txt").docker("debian:bookworm-slim"))
    step = Step(tool, step_name="walk")
    step.inputs.one = str(folder)
    step.inputs.many = [str(folder)]
    workflow = Workflow([step], "walk")
    workflow.outputs.out = step.outputs.out
    runners = (("nextflow", _nextflow_outputs), ("cwltool", partial(cwltool_outputs, cwltool.main.main)))
    printed = {runner: Path(run(workflow, tmp_path / runner)["out"]["path"]).read_text(encoding="utf-8")
               for runner, run in runners}
    assert printed["nextflow"] == printed["cwltool"] == "2\nfolder\n2\nfolder\n"


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.needs_cwltool
def test_a_file_named_by_a_file_uri_with_fields_of_its_path_is_read_as_cwltool_reads_it(tmp_path: Path) -> None:
    """A File written by a `file://` location, with a size, a checksum, a nameroot and a nameext, is the file there,
    as cwltool reads it."""
    import cwltool.main

    source = tmp_path / "uri.txt"
    source.write_text("by uri\n", encoding="utf-8")
    tool = (CommandLineTool("cat_uri", Inputs(source=Input(cwl.file, position=1)),
                            Outputs(out=Output(cwl.file, glob="out.txt"))).base_command("cat").stdout("out.txt"))
    step = Step(tool, step_name="cat_uri")
    step.inputs.source = {"class": "File", "location": source.as_uri(), "basename": "uri.txt", "size": 3,
                          "checksum": "sha1$0000000000000000000000000000000000000000", "nameroot": "other",
                          "nameext": ".bin"}
    workflow = Workflow([step], "cat_uri")
    runners = (("nextflow", _nextflow_outputs), ("cwltool", partial(cwltool_outputs, cwltool.main.main)))
    printed = {runner: Path(run(workflow, tmp_path / runner)["cat_uri~out"]["path"]).read_text(encoding="utf-8")
               for runner, run in runners}
    assert printed["nextflow"] == printed["cwltool"] == "by uri\n"


#: The runscript Apptainer 1.4.5 wrote for an OCI image whose ENTRYPOINT is `python3 -m ichnaea.segmentation` and
#: whose CMD is `--help`, as it is in that image.
RUNSCRIPT = DATA / "nextflow" / "service" / "ichnaea.runscript"


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.serial
def test_a_service_task_runs_its_command_after_the_images_runscript(tmp_path: Path) -> None:
    """As `singularity run --no-eval` does, a task's script runs the command after the image's
    runscript, each word as given, with no shell evaluation; with no runscript, as on this host, the command alone.

    The script Nextflow wrote runs again in a Linux container holding the real runscript, a stand-in for the
    entrypoint's program recording the words it gets.
    """
    word = "a $HOME \"q\" 'b' `id` $(id) \\ c"
    tool = CommandLineTool("words", Inputs(word=Input(cwl.string, position=3)), Outputs(
        out=Output(cwl.file, glob="out.txt")))
    step = Step(tool.argument("printf", position=1).argument("%s|", position=2).stdout("out.txt")
                .docker("debian:bookworm-slim"), step_name="words")
    step.inputs.word = word
    workflow = Workflow([step], "service_words")
    workflow.outputs.out = step.outputs.out
    applied = nextflow_applied(workflow, tmp_path)
    assert isinstance(applied, AppliedView), applied
    result = run_service(service(applied), tmp_path / "pipeline")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "pipeline" / "out" / "out.txt").read_text(encoding="utf-8") == f"{word}|"

    image = tmp_path / "image"
    image.mkdir()
    shutil.copy(next((tmp_path / "pipeline" / "work").rglob(".command.sh")), image / ".command.sh")
    shutil.copy(RUNSCRIPT, tmp_path / "runscript")
    (tmp_path / "python3").write_text("#!/bin/sh\nprintf '%s\\0' \"$@\" > argv\n", encoding="utf-8")
    for program in ("runscript", "python3"):
        (tmp_path / program).chmod(0o755)
    ran = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "-v", f"{image}:/task", "-w", "/task",
         "-v", f"{tmp_path / 'runscript'}:/.singularity.d/runscript:ro",
         "-v", f"{tmp_path / 'python3'}:/usr/local/bin/python3:ro",
         "debian:bookworm-slim", "bash", "-ue", ".command.sh"],
        capture_output=True, text=True, timeout=120, check=False)
    assert ran.returncode == 0, ran.stderr
    assert (image / "argv").read_text(encoding="utf-8").split("\0")[:-1] == [
        "-m", "ichnaea.segmentation", "printf", "%s|", word]


@pytest.mark.nextflow
@pytest.mark.serial
def test_two_workflows_started_from_one_base_path_each_run_their_own_pipeline(tmp_path: Path) -> None:
    """Each run's pipeline, work directory and Nextflow log are in `nextflow_<workflow>/` under the base path, so
    a run started before the other has read its pipeline runs its own, and its outputs are CWL objects naming the
    files it published into its own default outputs folder."""
    base = tmp_path / "base"
    other = supported_workflow()
    other.process_name = "other"
    other.steps[0].inputs.message = "hello from the other"
    handles = [workflow.start(target="nextflow", basepath=str(base)) for workflow in (supported_workflow(), other)]
    for handle, (name, text) in zip(handles, [("nextflow_public", "hello from Sophios"),
                                              ("other", "hello from the other")]):
        result = handle.wait()
        assert result.exit_code == 0 and result.outputs is not None
        file = result.outputs["file"]
        assert (file["class"], file["basename"]) == ("File", "stdout.txt")
        assert Path(file["path"]).read_text(encoding="utf-8") == f"{text}\n"
        folder = Path(file["path"]).parent  # the run's default outputs folder, which it publishes into
        assert folder.parent == base.resolve() and folder.name.startswith(f"outdir_nextflow_{name}_")
        assert json.loads((base / f"output_{name}.json").read_text(encoding="utf-8")) == result.outputs
        assert (base / f"nextflow_{name}" / ".nextflow.log").is_file()


_TEXT = st.text(st.characters(codec="utf-8", exclude_characters="\x00"))
_LITERAL = _TEXT.filter(lambda text: "$(" not in text and "${" not in text)
#: The floats the target lowers, whose text has no exponent: 0.0, and from 1e-4 up to 1e16 either way.
_VALUES = {"string": _TEXT, "int": st.integers(-2**31, 2**31 - 1), "boolean": st.booleans(),
           "float": st.just(0.0) | st.floats(1e-4, 1e16, exclude_max=True).flatmap(lambda x: st.sampled_from([x, -x]))}
#: Names a process script reads as the properties of its closure, and Nextflow's session, unless renamed.
_CLOSURE_NAMES = ["owner", "delegate", "thisObject", "resolveStrategy", "directive", "maximumNumberOfParameters",
                  "parameterTypes", "metaClass", "session"]
#: Names a script resolves to something else unless renamed, names every script declares, and plain ones.
_NAMES = ["channel", "log", "task", "env", "file", "main", "params", "Math", "String", "Map", "plain", *_CLOSURE_NAMES]


@st.composite
def _argv_tools(draw: st.DrawFn) -> dict[str, Any]:
    """A tool inside the supported subset: inputs `(name, type, value, position or None when unbound, prefix, optional,
    separate, valueFrom of itself)`, literal arguments, exported variables, a `lead` flag that may render nothing."""
    names = draw(st.lists(st.sampled_from(_NAMES), unique=True, max_size=4))
    literals = draw(st.lists(_LITERAL, max_size=2))
    positions = iter(draw(st.permutations(range(5, 5 + len(names) + len(literals)))))
    inputs = []
    for name in names:
        kind = draw(st.sampled_from([*_VALUES, "string[]", "int[]"]))
        optional = not kind.endswith("[]") and draw(st.booleans())
        value = draw(st.lists(_VALUES[kind[:-2]]) if kind.endswith("[]") else
                     st.none() | _VALUES[kind] if optional else _VALUES[kind])
        bound = kind == "boolean" or draw(st.booleans())
        prefix = draw(st.sampled_from(["-r", "--name", "--ratio=", "-x"])) if bound and (
            kind == "boolean" or draw(st.booleans())) else None
        inputs.append((name, kind, value, next(positions) if bound else None, prefix, optional,
                       not (prefix and kind in ("string", "int", "float") and draw(st.booleans())),
                       kind == "boolean" and draw(st.booleans())))
    strings = [f"$(inputs.{name})" for name, kind, *_, optional, _, _ in inputs if kind == "string" and not optional]
    env = draw(st.dictionaries(st.sampled_from(["GREETING", "LITERAL"]), _LITERAL | st.sampled_from(strings or [""])))
    return {"inputs": inputs, "arguments": [(next(positions), text) for text in literals], "env": env,
            "lead": draw(st.none() | st.booleans()), "shell": draw(st.booleans()),
            "names": (draw(st.sampled_from(["argv", "echo", "file", "Math", "run", "owner"])),
                      draw(st.sampled_from(["argv", "echo", "wf", "main"])))}


def _argv_workflow(spec: dict[str, Any]) -> Workflow:
    """``spec``'s tool, whose program prints each exported variable and then each argument it is given."""
    inputs, values = dict[str, Any](), dict[str, Any]()
    for name, kind, value, position, prefix, optional, separate, itself in spec["inputs"]:
        binding = {} if position is None else {"position": position, "flag": prefix, "separate": None if separate else
                                               False, "value_from": f"$(inputs.{name})" if itself else None}
        inputs[name] = Input(cwl.array(kind[:-2]) if kind.endswith("[]") else kind, required=not optional, **binding)
        values |= {} if value is None else {name: value}
    if spec["lead"] is not None:
        inputs["lead"], values["lead"] = Input(cwl.boolean, position=0, flag="env"), spec["lead"]
    script = "".join(f'printf "%s\\0" "${name}"; ' for name in spec["env"]) + 'for a; do printf "%s\\0" "$a"; done'
    tool = CommandLineTool("argv", Inputs(**inputs), Outputs(out=Output(cwl.file, glob="out.txt"))).stdout("out.txt")
    for position, word in [*enumerate(("sh", "-c", script, "sh"), start=1), *spec["arguments"]]:
        tool = tool.argument(word, position=position)
    for name, value in spec["env"].items():
        tool = tool.env_var(name, value)
    step = Step(tool.shell_command() if spec["shell"] else tool, step_name=spec["names"][0])
    for name, value in values.items():
        setattr(step.inputs, name, value)
    workflow = Workflow([step], spec["names"][1])
    workflow.outputs.out = step.outputs.out
    return workflow


def _nextflow_outputs(workflow: Workflow, directory: Path) -> dict[str, Any]:
    """The outputs of `workflow` run under Nextflow from `directory`, as `Workflow.run` gives them."""
    ran = workflow.run(target="nextflow", basepath=str(directory))
    assert ran is not None and ran.outputs is not None
    return dict(ran.outputs)


#: A value that would run as shell syntax unquoted; its second line starts at column 0.
_INJECTION = ("injected", "string", "price is $5; touch SHOULD_NOT_EXIST ' \" $(uname)\nsecond line", 12, None, False,
              True, False)
#: Each name a script resolves to something else unless renamed, holding a value it must print as it is. Indented
#: lines once lost their indentation, and `\r` became `\n`: Nextflow strips the indentation a script's lines share,
#: which a value's line at column 0, as in _INJECTION, hides.
_SCRIPT_NAMES = [(name, "string", value, 5 + index, None, False, True, False) for index, (name, value) in enumerate(
    zip(["task", "log", "channel", "Math", "String", "Map", "plain"],
        ["a\n  b", "x\r\tb", "it costs $HOME", "two words", "", "-n", "plain"]))]
#: Each name a process script reads as its closure's, holding a value of its own.
_PROPERTY_NAMES = [(name, "string", f"v_{name}", 5 + index, None, False, True, False)
                   for index, name in enumerate(_CLOSURE_NAMES)]


#: A flag either way and as its own valueFrom, an absent optional flag, optional values absent and present, a filled
#: and an empty array, an unbound absent optional, a literal holding `$`, and variables of a literal and an input's.
_EVERY_BINDING = {
    "lead": False, "shell": False, "names": ("argv", "argv"),
    "arguments": [(40, "printf '%s|' \"$1\" '$5' $ > out.txt")],
    "env": {"GREETING": "$(inputs.greeting)", "LITERAL": "it's a $5 \"deal\" \\n"},
    "inputs": [
        *_SCRIPT_NAMES, _INJECTION,
        ("greeting", "string", "x'; touch SHOULD_NOT_EXIST $(uname) \" \\ `id`\nsecond line", None, None, False, True,
         False),
        *((f"r{index}", "boolean", value, 20 + index, "-r", False, True, itself)
          for index, (value, itself) in enumerate([(True, False), (False, False), (True, True), (False, True)])),
        ("maybe", "boolean", None, 24, "-r", True, True, False),
        ("note", "string", None, None, None, True, True, False),
        *((f"{name}_{index}", kind, value if index else None, 25 + 4 * index + offset, prefix, True, separate, False)
          for index, values in enumerate([(), ("two words", 3, 0.5, "")])
          for offset, (name, kind, prefix, separate, value) in enumerate(zip(
              ["name", "count", "ratio", "plain"], ["string", "int", "float", "string"],
              ["--name", "--count", "--ratio=", None], [True, True, False, True], values or [None] * 4))),
        ("names", "string[]", ["alice", "bob"], 33, "--name", False, True, False),
        ("none", "string[]", [], 34, "--name", False, True, False)]}


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.needs_cwltool
@budget(3)
@given(_argv_tools())
@example(_EVERY_BINDING)
@example({"lead": True, "shell": True, "names": ("echo", "echo"), "env": {}, "arguments": [],
          "inputs": [*_SCRIPT_NAMES, _INJECTION]})
@example({"lead": False, "shell": False, "names": ("file", "wf"), "env": {}, "arguments": [], "inputs": _SCRIPT_NAMES})
@example({"lead": None, "shell": True, "names": ("Math", "main"), "env": {}, "arguments": [], "inputs": _SCRIPT_NAMES})
@example({"lead": None, "shell": False, "names": ("run", "wf"), "env": {}, "arguments": [], "inputs": _PROPERTY_NAMES})
def test_a_command_receives_the_arguments_cwltool_gives_it(
        tmp_path_factory: pytest.TempPathFactory, spec: dict[str, Any]) -> None:
    """A tool's values, flags, literals and variables reach its command byte for byte as under cwltool, and none runs
    as shell syntax."""
    import cwltool.main

    root = tmp_path_factory.mktemp("argv")
    runners = (("nextflow", _nextflow_outputs), ("cwltool", partial(cwltool_outputs, cwltool.main.main)))
    printed = {runner: Path(run(_argv_workflow(spec), root / runner)["out"]["path"]).read_bytes()
               for runner, run in runners}
    assert printed["nextflow"] == printed["cwltool"]
    assert not list(root.rglob("SHOULD_NOT_EXIST"))


@pytest.mark.nextflow
@pytest.mark.serial
def test_the_command_line_runs_the_nextflow_target_with_paths_read_beside_the_workflow(tmp_path: Path) -> None:
    """tests/core/data/nextflow/command_line is a workflow naming a file and an output directory by relative paths.
    Started from elsewhere, the run reads both beside the `.wic` file, makes the output directory there, which the
    tool's writable copy leaves empty, and writes the output object under the Sophios name of the output."""
    home = tmp_path / "beside"
    shutil.copytree(DATA / "nextflow" / "command_line", home)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = _sophios_cli(home, home / "workflow.wic", home, "--target", "nextflow", "--run_local", "--basepath",
                          "out", cwd=elsewhere, timeout=180)
    assert_succeeded(result)
    assert not (home / "autogenerated").exists()
    assert (home / "made").is_dir() and not any((home / "made").iterdir())
    outputs = json.loads((elsewhere / "out" / "output_workflow.json").read_text(encoding="utf-8"))
    made = outputs["copy_into~outDir"]
    assert (made["class"], made["basename"]) == ("Directory", "made")
    assert (Path(made["path"]) / "copied.txt").read_text(encoding="utf-8") == "copied text\n"
    assert sorted(path.name for path in elsewhere.iterdir()) == ["out"]


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.needs_cwltool
def test_the_command_line_writes_under_nextflow_the_outputs_it_writes_under_cwltool(tmp_path: Path) -> None:
    """tests/core/data/nextflow/command_line_alike holds what only the command line reaches: workflow inputs whose
    defaults are a list and a File by location, names that become one identifier, scatters over a default and an
    inherited requirement. Started from elsewhere, each target writes the same outputs, each under its Sophios name."""
    home = tmp_path / "beside"
    shutil.copytree(DATA / "nextflow" / "command_line_alike", home)
    outputs = {}
    for target in ("cwl", "nextflow"):
        elsewhere = tmp_path / target
        elsewhere.mkdir()
        result = _sophios_cli(home, home / "workflow.wic", home, "--target", target, "--run_local", "--basepath",
                              "out", cwd=elsewhere, timeout=180)
        assert_succeeded(result)
        written = json.loads((elsewhere / "out" / "output_workflow.json").read_text(encoding="utf-8"))
        outputs[target] = {name: observed(value) for name, value in written.items()}
    assert outputs["nextflow"] == outputs["cwl"]
    assert outputs["cwl"]["o-1"]["contents"] == "dash\n" and outputs["cwl"]["o_1"]["contents"] == "under\n"
    assert outputs["cwl"]["child~plain~vars"]["contents"] == "X=workflow Y=\n"
