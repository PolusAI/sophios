"""Each folder of tests/core/data/examples, run on every target under the run policy its expected.yaml states, does
what it states: a target its `refused` names refuses it by those codes, each with a fix; one its `fails` names fails,
its log holding the entry's `log`, and an error line or that line naming its `step`; any other gives the `outputs`
stated by class, basename and contents. No run changes the files beside the workflow. Each root of
tests/core/data/nextflow/refused is refused by the codes its folder states, each with a fix."""
import json
from pathlib import Path
from typing import Any

import pytest

from sophios.api.python.workflow import Workflow
from sophios.ir.backdoor import AppliedView
from sophios.ir.policy import RunPolicy
from sophios.ir.refusals import NotLowered
from sophios.nextflow.backdoor import service
from sophios.targets import TARGETS
from sophios.wic_types import TargetName

from .cases import case_dirs
from .helpers import (
    EXAMPLES, cwltool_run, example_workflow, examples, files_beside, nextflow_applied, nextflow_root, observed, run_service,
    stated, stated_policy,
)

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


def _under_cwltool(workflow: Workflow, directory: Path, policy: RunPolicy) -> tuple[int, Any, str]:
    """cwltool's exit code, output object and messages for the CWL `workflow` compiles to under `policy`."""
    import cwltool.main

    code, outputs, messages = cwltool_run(cwltool.main.main, workflow, directory, policy)
    return code, json.loads(outputs) if code == 0 else None, messages


def _under_nextflow(workflow: Workflow, directory: Path, policy: RunPolicy) -> tuple[int, Any, str]:
    """The exit code, output object and log of a run of `workflow` as Nextflow under `policy`, started as the Python
    API starts it."""
    handle = workflow.start(target='nextflow', basepath=str(directory / 'out'), policy=policy)
    status = handle.wait()
    assert status.exit_code is not None
    return status.exit_code, status.outputs, handle.logs()


_RUNS = {'cwl': _under_cwltool, 'nextflow': _under_nextflow}


@pytest.mark.parametrize('folder, target', _cases())
def test_an_example_does_on_each_target_what_it_states(folder: Path, target: TargetName, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The example's outputs, failure or refusal on `target` are those its expected.yaml states."""
    statement = stated(folder)
    policy = stated_policy(folder)
    directory = tmp_path / 'example'
    workflow = example_workflow(folder, directory)
    monkeypatch.chdir(directory)
    monkeypatch.setenv('NXF_OFFLINE', 'true')
    monkeypatch.setenv('NXF_AGENT_MODE', 'true')  # a run reads its records whatever mode Nextflow is in
    before = files_beside(directory)
    refused = statement.get('refused', {})
    if target in refused:
        with pytest.raises(NotLowered) as raised:
            workflow.compile(target=target, policy=policy)
        diagnostics = [diagnostic.to_json() for diagnostic in raised.value.diagnostics]
        assert [diagnostic['code'] for diagnostic in diagnostics] == refused[target]
        assert all(diagnostic['fix'] for diagnostic in diagnostics)
        return
    code, outputs, messages = _RUNS[target](workflow, directory, policy)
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


def _refused_roots() -> list[Any]:
    """Each root a folder of tests/core/data/nextflow/refused states, with the codes it states."""
    roots = []
    for family in case_dirs('nextflow/refused', 'roots'):
        directory, expected = family.values
        for name, codes in expected['roots'].items():
            roots.append(pytest.param(directory / name, codes, id=f'{family.id}-{Path(name).stem}'))
    return roots


@pytest.mark.parametrize('root, codes', _refused_roots())
def test_a_root_the_nextflow_back_door_refuses_is_refused_by_the_codes_it_states(root: Path, codes: list[str]) -> None:
    """The Nextflow back door refuses the root by the codes its folder states, each refusal with a fix."""
    refused = nextflow_root(root)
    assert isinstance(refused, NotLowered), root
    assert sorted({str(diagnostic.code) for diagnostic in refused.diagnostics}) == codes
    assert all(diagnostic.to_json()['fix'] for diagnostic in refused.diagnostics)


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.parametrize('name', ['publishing', 'null_output'])
def test_a_service_pipeline_publishes_what_a_run_returns(name: str, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """The outputs object the single-file pipeline of a compute service prints is what the example states, each
    path in the outputs folder."""
    folder = EXAMPLES / name
    directory = tmp_path / 'example'
    workflow = example_workflow(folder, directory)
    monkeypatch.chdir(directory)
    applied = nextflow_applied(workflow, directory)
    assert isinstance(applied, AppliedView), applied
    parts = service(applied)
    result = run_service(parts, directory)
    assert result.returncode == 0, result.stderr
    outputs, _ = json.JSONDecoder().raw_decode(result.stdout, result.stdout.index('{'))
    out = directory / 'out'
    assert all(Path(value['path']).is_relative_to(out) for value in _files(outputs.values()))
    assert {parts.output_names[name]: observed(value) for name, value in outputs.items()} == stated(folder)['outputs']


def _files(values: Any) -> list[Any]:
    """Each File or Directory object among output values."""
    objects = []
    for value in values:
        if isinstance(value, list):
            objects += _files(value)
        elif isinstance(value, dict):
            objects.append(value)
    return objects
