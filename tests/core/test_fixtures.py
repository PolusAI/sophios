"""Each folder of tests/core/data/examples, run on every target, does what its expected.yaml states: a target its
`refused` names refuses it by those codes, each with a fix; one its `fails` names fails, its log holding the entry's
`log`, and an error line or that line naming its `step`; any other gives the `outputs` stated by class, basename and contents. No run changes the files
beside the workflow."""
import json
from pathlib import Path
from typing import Any

import pytest

from sophios.api.python.workflow import Workflow
from sophios.ir.refusals import NotLowered
from sophios.targets import TARGETS, service_pipeline
from sophios.wic_types import TargetName

from .helpers import EXAMPLES, cwltool_run, example_workflow, examples, files_beside, observed, run_service, stated

#: What a target's runs need of the machine.
_MARKS = {'cwl': [pytest.mark.needs_cwltool], 'nextflow': [pytest.mark.nextflow, pytest.mark.serial]}


def _cases() -> list[Any]:
    """Each example on each target; an example whose statement has no reference run is not run on CWL."""
    cases = []
    for example in examples():
        folder = example.values[0]
        for target in TARGETS:
            if target == 'cwl' and stated(folder).get('reference') == 'none':
                continue
            cases.append(pytest.param(folder, target, id=f'{example.id}-{target}', marks=_MARKS[target]))
    return cases


def _under_cwltool(workflow: Workflow, directory: Path) -> tuple[int, Any, str]:
    """cwltool's exit code, output object and messages for the CWL `workflow` compiles to."""
    import cwltool.main

    code, outputs, messages = cwltool_run(cwltool.main.main, workflow, directory)
    return code, json.loads(outputs) if code == 0 else None, messages


def _under_nextflow(workflow: Workflow, directory: Path) -> tuple[int, Any, str]:
    """The exit code, output object and log of a run of `workflow` as Nextflow, started as the Python API starts it."""
    handle = workflow.start(target='nextflow', basepath=str(directory / 'out'))
    status = handle.wait()
    assert status.exit_code is not None
    return status.exit_code, status.outputs, handle.logs()


_RUNS = {'cwl': _under_cwltool, 'nextflow': _under_nextflow}


@pytest.mark.parametrize('folder, target', _cases())
def test_an_example_does_on_each_target_what_it_states(folder: Path, target: TargetName, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The example's outputs, failure or refusal on `target` are those its expected.yaml states."""
    statement = stated(folder)
    directory = tmp_path / 'example'
    workflow = example_workflow(folder, directory)
    monkeypatch.chdir(directory)
    monkeypatch.setenv('NXF_OFFLINE', 'true')
    before = files_beside(directory)
    refused = statement.get('refused', {})
    if target in refused:
        with pytest.raises(NotLowered) as raised:
            workflow.compile(target=target)
        diagnostics = [diagnostic.to_json() for diagnostic in raised.value.diagnostics]
        assert [diagnostic['code'] for diagnostic in diagnostics] == refused[target]
        assert all(diagnostic['fix'] for diagnostic in diagnostics)
        return
    code, outputs, messages = _RUNS[target](workflow, directory)
    failure = statement.get('fails', {}).get(target)
    if failure is None:
        assert code == 0, messages
        assert {name: observed(value) for name, value in outputs.items()} == statement['outputs']
    else:
        assert code != 0, messages
        if failure:  # a reference runner's own words are not stated, only that it fails
            assert failure['log'] in messages, messages
            assert any(failure['step'] in line for line in messages.splitlines()
                       if 'ERROR' in line or failure['log'] in line), messages
    assert {name: text for name, text in files_beside(directory).items() if name in before} == before


@pytest.mark.nextflow
@pytest.mark.serial
def test_a_service_pipeline_publishes_what_a_run_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The outputs object the single-file pipeline of a compute service prints is what the publishing example states,
    each path in the outputs folder."""
    folder = EXAMPLES / 'publishing'
    directory = tmp_path / 'example'
    workflow = example_workflow(folder, directory)
    monkeypatch.chdir(directory)
    result = run_service(service_pipeline(workflow), directory)
    assert result.returncode == 0, result.stderr
    outputs, _ = json.JSONDecoder().raw_decode(result.stdout, result.stdout.index('{'))
    out = directory / 'out'
    assert all(Path(value['path']).is_relative_to(out) for value in _files(outputs.values()))
    assert {name: observed(value) for name, value in outputs.items()} == stated(folder)['outputs']


def _files(values: Any) -> list[Any]:
    """Each File or Directory object among output values."""
    objects = []
    for value in values:
        if isinstance(value, list):
            objects += _files(value)
        elif isinstance(value, dict):
            objects.append(value)
    return objects
