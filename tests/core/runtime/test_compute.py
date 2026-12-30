"""`sophios.compute.build_request` and `Run` contract handling without a live compute service."""
from collections.abc import Iterator
import dataclasses
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socketserver
import stat
import sys
import tempfile
import threading
import typing

from hypothesis import example, given, strategies as st
from jsonschema import Draft202012Validator
import pytest
import requests

from sophios import compute, runners, settings
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout, types
from sophios.compute import RunConfig, SlurmSettings
from sophios.diagnostics import Code, SophiosError
from sophios.doors.nextflow import NextflowBackdoor, ServiceBundle
from sophios.runtime.status import RunState, RunStatus

from ..budgets import budget
from ..cases import cases, match
from ..helpers import ADAPTERS, REPO_ROOT, autoseg, load_core_tool, python_process

DOCS = REPO_ROOT / "docs"


def _writer_tool() -> Tool:
    return load_core_tool("writer")


def _workflow(
    out: str = "results/run7",
    model: str = "models/sam3.pt",
    name: str = "segment",
) -> tuple[Workflow, compute.InputValues]:
    inp = Inputs(out=types.Dir, model=types.File)
    tool = _writer_tool()
    step = Step("write", tool).bind(out=inp.out, model=inp.model)
    wf = Workflow(
        name,
        inputs=inp,
        steps=[step],
        outputs=Outputs(out=step.out),
    )
    return wf, Inputs.of(out=out, model=model)


def _sent(**fields: typing.Any) -> dict[str, typing.Any]:
    return {name: value for name, value in fields.items() if value is not None}


_Drawn = tuple[tuple[str | None, str | None], SlurmSettings, str | None] | None
_PARTITIONS: typing.Final = st.none() | st.sampled_from(["normal", "gpu", "a.b_c-1"])
_TIMES: typing.Final = st.none() | st.sampled_from(["30", "2:00:00", "1-00:00:00"])
_CONFIGS: typing.Final = st.none() | st.tuples(
    st.sampled_from([(None, None), ("/projects/lab/out", None), ("results", "/projects/lab")]),
    st.builds(
        SlurmSettings,
        partition=_PARTITIONS,
        time=_TIMES,
        memory=st.none() | st.sampled_from(["8G", "512M"]),
        steps_partition=_PARTITIONS,
        steps_time=_TIMES,
        gpu_partition=_PARTITIONS,
    ),
    st.none() | st.sampled_from(["DEBUG", "INFO", "WARNING", "ERROR"]),
)


@pytest.mark.fast
@budget(50)
@given(
    *[
        st.lists(st.sampled_from("/.~$: ") | st.text(max_size=3), min_size=1, max_size=6)
        .map("".join)
        .filter(bool)
    ]
    * 2,
    _CONFIGS,
)
@example("results/run7", "https://example.org/sam3.pt", (("results", "/projects/lab"), SlurmSettings(), None))
@example("/projects/lab/out", "models/sam3.pt", None)
@example(
    "~/results",
    "$HOME/sam3.pt",
    ((None, None), SlurmSettings(steps_partition="normal", gpu_partition="gpu"), None),
)
@example(
    "results/run7",
    "models/sam3.pt",
    (("/projects/lab/out", None), SlurmSettings(time="2:00:00", memory="8G"), "DEBUG"),
)
def test_the_request_carries_the_compiled_workflow_and_every_path_as_written(
    out: str,
    model: str,
    drawn: _Drawn,
) -> None:
    """`build_request` produces an inlined CWL workflow and preserves unexpanded remote paths verbatim."""
    workflow, inputs = _workflow(out, model)
    config = None
    said: dict[str, typing.Any] = {}
    if drawn is not None:
        (folder, relative_to), slurm, level = drawn
        config = RunConfig(folder).slurm_settings(slurm)
        if relative_to is not None:
            config.relative_to(relative_to)
        if level is not None:
            config.log_level(typing.cast(typing.Any, level))
        said = _sent(workflowOutDir=folder, basepath=relative_to, logLevel=level)
        said |= {
            job: sent
            for job, sent in (
                ("leader", _sent(partition=slurm.partition, time=slurm.time, memory=slurm.memory)),
                (
                    "steps",
                    _sent(
                        partition=slurm.steps_partition,
                        time=slurm.steps_time,
                        gpuPartition=slurm.gpu_partition,
                    ),
                ),
            )
            if sent
        }
    request = compute.build_request(workflow, config, inputs=inputs)
    assert {name: value for name, value in request.items() if name not in ("id", "workflow", "inputs")} == said
    assert request["workflow"]["class"] == "Workflow" and request["workflow"]["cwlVersion"] == "v1.2"
    steps = request["workflow"]["steps"]
    step_list = list(steps.values()) if isinstance(steps, dict) else steps
    assert all(isinstance(step["run"], dict) for step in step_list)
    assert request["inputs"] == {
        "out": {"class": "Directory", "location": out},
        "model": {"class": "File", "location": model},
    }


_PATHS: typing.Final = (
    st.lists(st.sampled_from("/.~$: ") | st.text(max_size=3), min_size=1, max_size=6)
    .map("".join)
    .filter(lambda text: bool(text) and "://" not in text)
)


@pytest.mark.fast
@budget(50)
@given(_PATHS, _PATHS, _PATHS, st.sampled_from(["single", "scattered"]), st.booleans())
@example("plate1", "models", "segmentation", "single", True)
@example("/projects/lab/plate1", "/projects/lab/models", "segmentation", "single", False)
@example("plate1", "models", "/projects/lab/masks", "scattered", True)
@example("~/plate1", "$HOME/models", "seg/p1", "single", False)
def test_a_nextflow_request_is_the_service_form_with_every_path_as_written_and_each_output_folder_by_its_name(
    plate: str,
    models: str,
    folder: str,
    bound: str,
    basepath: bool,
) -> None:
    """`target='nextflow'` emits single-file Singularity service form, refusing absolute output folders."""
    scatter = bound == "scattered"
    workflow, inputs = autoseg(plate, [folder, "segmentation-b"] if scatter else folder, models, on_workflow=True)
    config = RunConfig("results").relative_to("/projects/lab") if basepath else None
    if folder.startswith("/"):
        with pytest.raises(compute.RequestRefused) as refused:
            compute.build_request(workflow, config, inputs=inputs, target="nextflow")
        assert refused.value.messages == (
            f"input output: {folder} is an output folder given an absolute path, which only target='cwl' writes "
            "there, in place: give it a name, such as 'masks', and it lands in the outputs folder under that name",
        )
        return
    request = compute.build_request(workflow, config, inputs=inputs, target="nextflow")
    svc = NextflowBackdoor().compile_service(workflow.to_kernel())
    assert isinstance(svc, ServiceBundle)
    made = [{"class": "Directory", "basename": name, "listing": []} for name in ([folder, "segmentation-b"])]
    assert request == {
        "id": request["id"],
        "engine": "nextflow",
        "workflow": {"files": {"main.nf": svc.script}},
        "inputs": {
            "input": {"class": "Directory", "location": plate},
            "output": made if scatter else made[0],
            "model": {"class": "Directory", "location": models},
        },
        **({"workflowOutDir": "results", "basepath": "/projects/lab"} if basepath else {}),
    }
    assert Draft202012Validator(compute.SCHEMA).is_valid(request)


_OUT_FOLDER = {
    ("File", "report.txt", False): "out_report",
    ("File", "report.txt", True): "out_report_w",
    ("File", "$(inputs.data.basename)/report.txt", False): "out_report_js",
    ("File", "$(inputs.data.basename)/report.txt", True): "out_report_js_w",
    ("Directory", "$(inputs.data.basename)", False): "out_dir",
    ("Directory", "$(inputs.data.basename)", True): "out_dir_w",
    ("Directory", "$(inputs.data.basename)/sub", False): "out_sub",
    ("Directory", "$(inputs.data.basename)/sub", True): "out_sub_w",
}


@pytest.mark.fast
@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("folder", ["plate1", "/projects/lab/plate1"])
@pytest.mark.parametrize(
    ("kind", "glob"),
    [
        ("File", "report.txt"),
        ("File", "$(inputs.data.basename)/report.txt"),
        ("Directory", "$(inputs.data.basename)"),
        ("Directory", "$(inputs.data.basename)/sub"),
    ],
)
def test_an_output_folder_is_a_folder_its_tool_stages_writable_and_returns_by_a_directory_output(
    kind: str,
    glob: str,
    folder: str,
    writable: bool,
) -> None:
    """Writable staged Directory inputs captured as a Directory output are treated as Nextflow output folders."""
    tool = load_core_tool(_OUT_FOLDER[(kind, glob, writable)])
    inp = Inputs(count_data=types.Dir)
    step = Step("count", tool).bind(data=inp.count_data)
    workflow = Workflow("count", inputs=inp, steps=[step], outputs=Outputs(out=step.out))
    inputs = Inputs.of(count_data=folder)
    assert compute.build_request(workflow, inputs=inputs)["inputs"] == {
        "count_data": {"class": "Directory", "location": folder}
    }
    output_folder = writable and kind == "Directory"
    if output_folder and folder.startswith("/"):
        with pytest.raises(compute.RequestRefused, match=f"^\\[cmp001\\] input count_data: {folder} is an output"):
            compute.build_request(workflow, inputs=inputs, target="nextflow")
        return
    made = {"class": "Directory", "basename": folder, "listing": []}
    assert compute.build_request(workflow, inputs=inputs, target="nextflow")["inputs"] == {
        "count_data": made if output_folder else {"class": "Directory", "location": folder}
    }


@pytest.mark.fast
def test_a_nextflow_request_sends_an_input_only_a_steps_when_reads() -> None:
    """Workflow inputs referenced only by a `.when(...)` guard are included in Nextflow service params."""
    word = Inputs(word=types.String)
    echo = Tool(
        "echo",
        inputs=word,
        outputs=Outputs(out=stdout("out.txt")),
        command=["echo", word.word],
    )
    inp = Inputs(go=types.String, gated_word=types.String)
    gated = Step("gated", echo).bind(word=inp.gated_word).when(inp.go == "yes")
    told = Step("told", echo).bind(word=inp.go)
    workflow = Workflow(
        "gated",
        inputs=inp,
        steps=[gated, told],
        outputs=Outputs(told=told.out),
    )
    req = compute.build_request(workflow, inputs=Inputs.of(go="yes", gated_word="hi"), target="nextflow")
    assert req["inputs"] == {"go": "yes", "gated_word": "hi"}


@pytest.mark.fast
@pytest.mark.parametrize("target", ["Nextflow", "nf", "CWL", "toil"])
def test_a_target_the_compile_refuses_is_refused_as_the_compile_refuses_it(target: str) -> None:
    """Unknown `target` names raise identical `ValueError` messages across `Workflow.compile` and `compute`."""
    unknown = typing.cast(typing.Any, target)
    wf, _ = _workflow()
    with pytest.raises(ValueError) as compiled:
        wf.compile(target=unknown)
    with pytest.raises(ValueError) as built:
        compute.build_request(wf, target=unknown)
    with pytest.raises(ValueError) as sent:
        compute.request_for("r1", {"class": "Workflow", "cwlVersion": "v1.2"}, {}, target=unknown)
    assert (
        str(built.value)
        == str(sent.value)
        == str(compiled.value)
        == f"unknown target {target!r}; the targets are cwl, nextflow"
    )


_ID: typing.Final = Draft202012Validator(compute.SCHEMA["$defs"]["Id"])
_FITTED: typing.Final = {"a b/c": "a-b-c", "...": "run"}
_NOW: typing.Final = datetime(2026, 10, 26, 14, 22, 5, tzinfo=timezone.utc)
_NAMES: typing.Final = st.one_of(
    st.integers(0, 300).flatmap(lambda size: st.text(min_size=size, max_size=size)),
    st.integers(0, 130).flatmap(lambda size: st.text("aZ09._-", min_size=size, max_size=size)),
)


@pytest.mark.fast
@budget(100)
@given(name=_NAMES, now=st.datetimes(datetime(1000, 1, 1), timezones=st.just(timezone.utc)))
@example(name="segment", now=_NOW)
@example(name="a b/c", now=_NOW)
@example(name="...", now=_NOW)
@example(name=".hidden", now=_NOW)
@example(name="__x", now=_NOW)
@example(name="é" * 5, now=_NOW)
@example(name="", now=_NOW)
@example(name="x" * 300, now=_NOW)
@example(name="-", now=_NOW)
@example(name="ok.name_1-2", now=_NOW)
def test_a_run_id_is_the_workflow_name_the_time_and_four_hex_digits_within_the_services_rule(
    name: str,
    now: datetime,
) -> None:
    """`new_run_id` fits every workflow name into `<name>-<UTC yyyymmddThhmmss>-<4 hex>` under the schema's `Id`."""
    made = compute.new_run_id(name, now)
    prefix, stamp, suffix = made.rsplit("-", 2)
    assert _ID.is_valid(made) and re.fullmatch("[0-9a-f]{4}", suffix)
    assert stamp == re.sub("[-:]", "", now.isoformat()[:19])
    if name in _FITTED or _ID.is_valid(name) and len(name) <= 107:
        assert prefix == _FITTED.get(name, name)
    assert len({compute.new_run_id(name, now) for _ in range(8)}) > 1


@pytest.mark.fast
def test_a_request_is_refused_or_sent_as_the_vendored_schema_says(tmp_path: Path) -> None:
    """Invalid `RunConfig` / `SlurmSettings` fields and `cwl_subinterpreter` declarations fail closed."""
    Draft202012Validator.check_schema(compute.SCHEMA)
    assert Draft202012Validator(compute.SCHEMA).is_valid(compute.SCHEMA["examples"][0])
    sec_tool = Tool("sec_t", command=["true"], secrets=["API_TOKEN"])
    sec_wf = Workflow("sec_wf", steps=[Step("s", sec_tool)])
    for target in ("cwl", "nextflow"):
        with pytest.raises(compute.RequestRefused, match="task secrets"):
            compute.build_request(sec_wf, target=target)
    wf, inputs = _workflow()
    with pytest.raises(compute.RequestRefused) as refused:
        compute.build_request(
            wf,
            RunConfig("results")
            .relative_to("projects/lab")
            .slurm_settings(SlurmSettings(time="3 days", memory="8GB", steps_partition="a b", steps_time="0-0"))
            .log_level("LOUD"),  # type: ignore[arg-type]
            inputs=inputs,
        )
    assert [line.partition(":")[0] for line in refused.value.messages] == [
        "relative_to('projects/lab') is not an absolute path",
        "SlurmSettings(time=...)",
        "SlurmSettings(memory=...)",
        "SlurmSettings(steps_partition=...)",
        "SlurmSettings(steps_time=...)",
        "log_level(...)",
    ]
    workflow = {"class": "Workflow", "cwlVersion": "v1.2"}
    path: typing.Any = Path("/x")
    for config, said in (
        (RunConfig(path), f"RunConfig(...): {path!r} is not the outputs folder: "),
        (RunConfig("r").relative_to(path), f"relative_to(...): {path!r} is not an absolute directory on the cluster"),
    ):
        with pytest.raises(compute.RequestRefused) as refused:
            compute.request_for("r1", workflow, {}, config)
        ((line,),) = [refused.value.messages]
        assert line.startswith(said), line

    watch_cfg = RunConfig("results").relative_to("/shared").watch(
        runners.Watch(ADAPTERS / "cat.cwl", live={"file": "out.txt"})
    )
    with pytest.raises(compute.RequestRefused, match="Watch"):
        compute.build_request(wf, watch_cfg, inputs=inputs)
    pol_cfg = RunConfig("results").relative_to("/shared").policy(runners.RunPolicy(retries=2))
    with pytest.raises(compute.RequestRefused, match="policy"):
        compute.build_request(wf, pol_cfg, inputs=inputs)

    properties = compute.SCHEMA["properties"]
    defs = compute.SCHEMA["$defs"]
    assert sorted(settings.SLURM_FIELDS.values()) == sorted(
        (job, key) for job in ("leader", "steps") for key in defs[job.capitalize()]["properties"]
    )
    assert list(settings.SLURM_FIELDS) == [field.name for field in dataclasses.fields(SlurmSettings)]
    core = {"id": "r1", "workflow": workflow, "inputs": {}}
    every = (
        RunConfig("results")
        .relative_to("/projects/lab")
        .log_level("DEBUG")
        .slurm_settings(SlurmSettings(**{field.name: "10" for field in dataclasses.fields(SlurmSettings)}))
    )
    assert set(compute.request_for("r1", workflow, {}, every)) == set(properties) - {"engine"}
    assert compute.request_for("r1", workflow, {}, RunConfig()) == compute.request_for("r1", workflow, {}) == core
    levels = typing.get_args(typing.get_type_hints(RunConfig.log_level)["level"])
    assert set(levels) == set(properties["logLevel"]["enum"])
    config = RunConfig("results").relative_to("/shared/lab").slurm_settings(SlurmSettings(time="2:00:00", memory="4G"))
    config.slurm_settings(SlurmSettings(steps_time="30:00")).relative_to("/shared/lab2")
    assert compute.request_for("r1", workflow, {}, config) == core | {
        "workflowOutDir": "results",
        "basepath": "/shared/lab2",
        "steps": {"time": "30:00"},
    }


_SERVICE: typing.Final = {"Server": "slurm-driver/3.0.0"}


def _raw(status: int, text: str, headers: dict[str, str]) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = text.encode()
    response.headers.update(headers)
    return response


def _answer(status: int, body: object, headers: dict[str, str] | None = None) -> requests.Response:
    return _raw(status, json.dumps(body), {"Content-Type": "application/json", **_SERVICE, **(headers or {})})


_WINDOWS: typing.Final = "the compute client needs macOS, Linux or WSL"


def _serving(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[tuple[str, ...], requests.Response | BaseException | list[requests.Response | BaseException]],
) -> list[tuple[str, str, typing.Any]]:
    if sys.platform == "win32":
        pytest.skip(_WINDOWS)
    calls: list[tuple[str, str, typing.Any]] = []

    def request(_: requests.Session, method: str, url: str, **options: object) -> requests.Response:
        path = url.split("://", 1)[1].split("/", 1)[1]
        calls.append((method, path, options.get("timeout")))
        found = answers[(method, path)]
        if isinstance(found, list):
            found = found.pop(0)
        if isinstance(found, BaseException):
            raise found
        return found

    monkeypatch.setattr(requests.Session, "request", request)
    return calls


_SPOKEN: typing.Final = {
    "GET openapi.json": {"json": {"openapi": "3.1.0", "info": {"version": "3.0.0"}}},
    "GET runs/r1": {"json": {"id": "r1", "state": "RUNNING"}},
}


def _given(answer: dict[str, typing.Any]) -> requests.Response | BaseException:
    if "raise" in answer:
        name = answer["raise"]
        return KeyboardInterrupt() if name == "KeyboardInterrupt" else getattr(requests.exceptions, name)(name)
    status = answer.get("status", 200)
    if "json" in answer:
        return _answer(status, answer["json"], answer.get("headers"))
    return _raw(status, answer["text"], _SERVICE) if "text" in answer else _raw(status, answer["page"], {})


def _seen(value: object) -> object:
    if isinstance(value, RunStatus):
        return json.loads(
            json.dumps(
                dataclasses.asdict(value),
                default=lambda field: field.name if isinstance(field, RunState) else field.isoformat(),
            )
        )
    return value.id if isinstance(value, compute.Run) else value


@pytest.mark.fast
def test_a_run_makes_of_the_services_answers_what_its_contract_says(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """All fixtures under `data/compute-service` match `Service`/`Run` answers, retries, and `cmp001`/`cmp002`."""
    expected = {"raises", "returns", "stdout", "stderr", "pauses", "calls"}
    for case in (
        param.values[0]
        for param in cases(
            "compute-service",
            "do",
            "answers",
            "raises",
            "returns",
            "stdout",
            "stderr",
            "pauses",
            "calls",
            "patience",
        )
    ):
        assert case.keys() - {"id", "why", "do", "patience", "answers"} <= expected and case.keys() & expected, case
        with monkeypatch.context() as patches:
            seen = _answered(patches, capsys, case)
        for key in case.keys() & seen.keys() | {"raises"}:
            assert match(case.get(key), seen[key]), (case["id"], key, seen[key])

    errors = compute.ComputeError.__subclasses__()
    assert [(error, error.code) for error in errors] == [
        (compute.RequestRefused, "cmp001"),
        (compute.ServiceUnavailable, "cmp002"),
    ]
    assert not issubclass(compute.ComputeError, SophiosError)
    assert not {error.code for error in errors} & {code.value for code in Code}
    documented = set(re.findall(r"\bcmp\d{3}\b", (DOCS / "execution" / "compute-service.md").read_text("utf-8")))
    assert documented == {error.code for error in errors}
    refused = compute.RequestRefused("one", "two")
    assert (refused.messages, str(refused)) == (("one", "two"), "[cmp001] one\n[cmp001] two")

    calls = _serving(monkeypatch, {})
    n = Inputs(n=types.Int)
    count_tool = Tool("count", inputs=n, command=["echo", n.n])
    inp = Inputs(n=types.Int)
    wf = Workflow("count", inputs=inp, steps=[Step("count", count_tool).bind(n=inp.n)])
    with pytest.raises(SophiosError) as raised:
        compute.Service("unix:///api.sock").submit(wf, inputs=Inputs.of(n="not an int"))
    assert [diagnostic.code for diagnostic in raised.value.diagnostics] == [Code.E203]
    assert not calls


def _answered(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    pauses: list[float] = []
    monkeypatch.setattr(compute.time, "sleep", pauses.append)
    monkeypatch.setattr(compute, "PATIENCE", float(case.get("patience", compute.PATIENCE)))
    calls = _serving(
        monkeypatch,
        {
            tuple(call.split(" ")): [_given(each) for each in answer] if isinstance(answer, list) else _given(answer)
            for call, answer in {**_SPOKEN, **case["answers"]}.items()
        },
    )
    returned: list[object] = []
    raised: dict[str, list[str]] | None = None
    first, *then = case["do"]
    try:
        svc = compute.Service("unix:///api.sock")
        if first == "submit":
            wf, inp = _workflow()
            run = svc.submit(wf, inputs=inp)
        else:
            run = getattr(svc, first)("r1")
        returned = [run, *(getattr(run, verb)() for verb in then)]
    except (compute.ComputeError, TimeoutError, KeyboardInterrupt) as error:
        raised = {type(error).__name__: list(getattr(error, "messages", [str(error)]))}
    printed = capsys.readouterr()
    return {
        "returns": [_seen(value) for value in returned],
        "stdout": printed.out,
        "stderr": printed.err,
        "raises": raised,
        "pauses": pauses,
        "calls": [[method, path, *limits] for method, path, limits in calls],
    }


@pytest.mark.fast
def test_a_nextflow_run_is_refused_in_one_line_by_a_service_of_contract_3_0_0_and_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract 3.0.0 refuses `target='nextflow'` before `POST /runs`; 3.1.0 accepts it."""
    calls = _serving(
        monkeypatch,
        {
            ("GET", "openapi.json"): [_answer(200, {"info": {"version": version}}) for version in ("3.0.0", "3.1.0")],
            ("POST", "runs"): _answer(201, {"id": "x", "state": "QUEUED", "slurmJobId": "7"}),
        },
    )
    workflow, inputs = autoseg("plate1", "segmentation", "models", on_workflow=True)
    with pytest.raises(compute.RequestRefused) as refused:
        compute.Service("unix:///api.sock").submit(workflow, inputs=inputs, target="nextflow")
    assert refused.value.messages == (
        "the compute service at unix:///api.sock speaks contract 3.0.0, which runs no Nextflow, as 3.1.0 does: "
        "upgrade the service, or submit with target='cwl'",
    )
    assert compute.Service("unix:///api.sock").submit(workflow, inputs=inputs, target="nextflow").id == "x"
    assert [call[:2] for call in calls] == [("GET", "openapi.json"), ("GET", "openapi.json"), ("POST", "runs")]


class _Driver(BaseHTTPRequestHandler):
    server_version = "slurm-driver/3.0.0"
    sys_version = ""
    answers: typing.ClassVar = {
        ("GET", "/openapi.json"): (200, {"openapi": "3.1.0", "info": {"version": "3.0.0"}}),
        ("GET", "/runs/r1"): (200, {"id": "r1", "state": "RUNNING"}),
        ("POST", "/runs/r1/cancel"): (
            403,
            {
                "errors": [
                    {
                        "message": "run r1 was submitted by alice: only alice, or "
                        "the service account, may cancel it"
                    }
                ]
            },
        ),
    }

    def _answer(self) -> None:
        status, body = self.answers[(self.command, self.path)]
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _answer

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture(name="driver")
def _driver() -> Iterator[Path]:
    if sys.platform == "win32":
        pytest.skip(_WINDOWS)
    with tempfile.TemporaryDirectory() as directory, socketserver.ThreadingUnixStreamServer(
        str(Path(directory) / "api.sock"), _Driver
    ) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield Path(directory) / "api.sock"
        server.shutdown()


_SSH = """#!{python}
import json, os, signal, socket, sys, threading, time
from pathlib import Path
with (Path(__file__).parent / 'calls').open('a', encoding='utf-8') as calls:
    print(json.dumps([os.getpid(), signal.getsignal(signal.SIGINT) == signal.SIG_IGN, *sys.argv[1:]]), file=calls)
if sys.argv[-1].endswith('nowhere'):
    sys.exit(print('ssh: Could not resolve hostname nowhere: Name or service not known', file=sys.stderr) or 255)
if sys.argv[-1].endswith('slow'):
    time.sleep(60)
local, remote = sys.argv[sys.argv.index('-L') + 1].split(':')

def relay(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass

listener = socket.socket(socket.AF_UNIX)
listener.bind(local)
listener.listen()
while True:
    near, _ = listener.accept()
    far = socket.socket(socket.AF_UNIX)
    try:
        far.connect(remote)
    except OSError as error:
        print(f'channel 2: open failed: connect failed: {error.strerror}', file=sys.stderr)
        near.close()
        continue
    for ends in ((near, far), (far, near)):
        threading.Thread(target=relay, args=ends, daemon=True).start()
"""


@pytest.fixture(name="ssh_calls")
def _ssh_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if sys.platform == "win32":
        pytest.skip(_WINDOWS)
    ssh = tmp_path / "ssh"
    ssh.write_text(_SSH.replace("{python}", sys.executable), encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "calls"


def _ssh_run(calls: Path) -> tuple[int, bool, list[str], Path]:
    (line,) = calls.read_text("utf-8").splitlines()
    pid, ignores_ctrl_c, *arguments = json.loads(line)
    return pid, ignores_ctrl_c, arguments, Path(arguments[arguments.index("-L") + 1].split(":")[0]).parent


def _ended(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == "win32", reason=_WINDOWS)
def test_the_service_is_reached_at_its_socket_or_through_an_ssh_forward_that_never_outlives_it(
    driver: Path,
    ssh_calls: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unix socket and SSH socket forwarding connect, clean up private socket dirs, and terminate child `ssh`."""
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    with compute.Service(f"unix://{driver}") as service:
        assert service.attach("r1").status().state is RunState.RUNNING
        with pytest.raises(compute.RequestRefused) as refused:
            service.attach("r1").cancel()
    assert refused.value.messages == (
        "run r1 was submitted by alice: only alice, or the service account, may cancel it",
    )
    for url in ("http://cluster:7998", "https://compute.example.org", "cluster"):
        with pytest.raises(compute.ServiceUnavailable) as unavailable:
            compute.Service(url)
        assert unavailable.value.messages == (
            f"{url} is not where the compute service is: it is reached over SSH, as ssh://[user@]host[:port][/socket] "
            "(the socket by default /run/slurm-driver/api.sock), or on its own host, as unix:///socket; http:// and "
            "https:// need an HTTPS gateway in front of the service, which there is not yet",
        )

    with compute.Service(f"ssh://alice@cluster:2222{driver}") as service:
        run = service.attach("r1")
        assert run.status().state is RunState.RUNNING
        pid, ignores_ctrl_c, arguments, directory = _ssh_run(ssh_calls)
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert arguments == [
        "-N",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "StreamLocalBindUnlink=yes",
        "-o",
        "ControlPath=none",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        "-L",
        f"{directory / 'api.sock'}:{driver}",
        "ssh://alice@cluster:2222",
    ]
    assert ignores_ctrl_c and _ended(pid) and not directory.exists()
    with pytest.raises(compute.ServiceUnavailable) as unavailable:
        run.status()
    assert unavailable.value.messages == (
        f"Service('ssh://alice@cluster:2222{driver}') is closed: a new one follows its runs again, as "
        f"Service('ssh://alice@cluster:2222{driver}').attach(run id)",
    )

    ssh_calls.unlink()
    with compute.Service(f"ssh://cluster{driver}") as service:
        forward = service._client.forward
        assert forward is not None
        ssh, held = forward
        ssh.kill()
        ssh.wait()
        (Path(held) / "ssh.log").write_text("Timeout, server cluster not responding.\n", "utf-8")
        with pytest.raises(compute.ServiceUnavailable) as unavailable:
            service.attach("r1")
    assert unavailable.value.messages == (
        f"the compute service at ssh://cluster{driver} could not be reached: ssh ended, and its forward with it; a "
        "new Service forwards it again",
        "Timeout, server cluster not responding.",
    )
    assert not Path(held).exists()

    ssh_calls.unlink()
    sleep = compute.time.sleep

    def interrupted(_: float) -> None:
        while not ssh_calls.exists() or not ssh_calls.read_text("utf-8"):
            sleep(0.01)
        raise KeyboardInterrupt

    with monkeypatch.context() as patches:
        patches.setattr(compute.time, "sleep", interrupted)
        with pytest.raises(KeyboardInterrupt):
            compute.Service("ssh://slow")
    pid, _, _, directory = _ssh_run(ssh_calls)
    assert _ended(pid) and not directory.exists()

    ssh_calls.unlink()
    python_process(
        "-c",
        f"from sophios.compute import Service; Service('ssh://cluster{driver}')",
        check=True,
        timeout=60,
    )
    pid, _, _, directory = _ssh_run(ssh_calls)
    assert _ended(pid) and not directory.exists()

    for url, said in (
        ("ssh://alice@nowhere", "ssh: Could not resolve hostname nowhere: Name or service not known"),
        ("ssh://cluster", "channel 2: open failed: connect failed: No such file or directory"),
    ):
        ssh_calls.unlink()
        with pytest.raises(compute.ServiceUnavailable) as unavailable:
            compute.Service(url)
        pid, _, arguments, directory = _ssh_run(ssh_calls)
        assert unavailable.value.messages == (
            f"ssh to {url.removeprefix('ssh://')} did not forward the compute service's socket "
            "/run/slurm-driver/api.sock:",
            said,
        )
        assert arguments[-2] == f"{directory / 'api.sock'}:/run/slurm-driver/api.sock"
        assert _ended(pid) and not directory.exists()

    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    with pytest.raises(compute.ServiceUnavailable) as unavailable:
        compute.Service("ssh://cluster")
    assert unavailable.value.messages == ("ssh could not be run: [Errno 2] No such file or directory: 'ssh'",)
    assert not list((tmp_path / "temp").iterdir())
