"""Each folder of tests/core/data/examples, run on every target, does what its expected.yaml states: a target its
`refused` names refuses it by those codes, each with a fix; one its `fails` names fails, its log holding the entry's
`log`, and an error line or that line naming its `step`; any other gives the `outputs` stated by class, basename
and contents. No run changes the files beside the workflow. The folders of `NEW_DOOR` also do what they state
through the rebuilt Nextflow back door, its pipeline linted and run by `nextflow` itself, and those of
`NEW_DOOR_REFUSES` are refused by it."""
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from sophios.api.python.workflow import Workflow
from sophios.ir.backdoor import AppliedView, apply
from sophios.ir.locations import absolute_paths
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import bind
from sophios.runtime.backends import cwl_objects, recorded_outputs
from sophios.nextflow.backdoor import CONFIG, MAIN, NEXTFLOW, PARAMS, NextflowPipeline, assemble
from sophios.nextflow.backdoor.pieces import Piece
from sophios.targets import TARGETS, compile_workflow_view, service_pipeline
from sophios.wic_types import TargetName

from .helpers import (
    EXAMPLES, cwltool_run, example_workflow, examples, files_beside, observed, run_nextflow, run_service, stated,
)

#: The examples the rebuilt Nextflow back door runs so far.
NEW_DOOR = ['absent_text', 'captured_text', 'captured_text_over_the_limit', 'commands', 'conditions_and_scatter',
            'echo_stdout', 'empty_list', 'entry_text', 'float_output', 'float_text', 'names_as_written', 'nested',
            'outputs', 'publishing', 'resources', 'scatter_methods', 'staged_names', 'staged_paths', 'staging',
            'stdin_input', 'step_inputs', 'step_only_inputs', 'stops_absent_variable', 'stops_optional_output_two_matches',
            'stops_pick_first_of_none', 'stops_pick_only_of_none', 'stops_pick_only_of_two',
            'stops_required_output_no_match', 'stops_single_output_several_matches', 'stops_two_entries_share_a_name',
            'stops_when_is_not_finite', 'when_null_and_bool', 'written_tools']
# stops_entry_and_staged_input_share_a_name states the stop of the Nextflow door a run takes today; the rebuilt one
# stages each input apart, as cwltool does, and gives cwltool's outputs, which the folder states once runs take it.
#: The examples the rebuilt Nextflow back door refuses so far, by codes their expected.yaml states.
NEW_DOOR_REFUSES = ['required_input_without_value', 'container_command_can_be_empty', 'file_default',
                    'file_literal']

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


def _through_new_door(name: str, directory: Path, monkeypatch: pytest.MonkeyPatch) -> AppliedView[Piece] | NotLowered:
    """The example `name`, copied to `directory`, as the rebuilt back door applies it."""
    workflow = example_workflow(EXAMPLES / name, directory)
    monkeypatch.chdir(directory)
    _, view = compile_workflow_view(workflow)
    return apply(bind(view, values=absolute_paths(view.values, directory)), NEXTFLOW)


@pytest.mark.parametrize('name', NEW_DOOR_REFUSES)
def test_an_example_the_new_door_refuses_is_refused_by_codes_it_states(name: str, tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The rebuilt back door refuses the example by codes its expected.yaml states for Nextflow, each with a fix."""
    refused = _through_new_door(name, tmp_path / 'example', monkeypatch)
    assert isinstance(refused, NotLowered), refused
    codes = {diagnostic.to_json()['code'] for diagnostic in refused.diagnostics}
    assert codes <= set(stated(EXAMPLES / name)['refused']['nextflow'])
    assert all(diagnostic.fix for diagnostic in refused.diagnostics)


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.parametrize('name', NEW_DOOR)
def test_an_example_through_the_new_door_does_what_it_states(name: str, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """The pipeline the rebuilt back door assembles for the example passes `nextflow lint`, and its run records the
    outputs the example states, by their Sophios names, as a run reads them, or fails as it states; no run changes
    the files beside the workflow."""
    directory = tmp_path / 'example'
    applied = _through_new_door(name, directory, monkeypatch)
    before = files_beside(directory)
    assert isinstance(applied, AppliedView), applied
    pipeline = assemble(applied, 'docker')
    result = _linted_and_run(pipeline, tmp_path / 'pipeline')
    messages = result.stdout + result.stderr
    failure = stated(EXAMPLES / name).get('fails', {}).get('nextflow')
    if failure is None:
        assert result.returncode == 0, messages
        published = {pipeline.output_names[output]: observed(cwl_objects(value))
                     for output, value in recorded_outputs(result.stdout)}
        assert published == stated(EXAMPLES / name)['outputs']
    else:
        assert result.returncode != 0, messages
        assert failure['log'] in messages, messages
        assert any(failure['step'] in line for line in messages.splitlines()
                   if 'ERROR' in line or failure['log'] in line), messages
    assert {entry: text for entry, text in files_beside(directory).items() if entry in before} == before


def _linted_and_run(pipeline: NextflowPipeline, run: Path) -> subprocess.CompletedProcess[str]:
    """`pipeline` written to `run`, its output folders made, and run there once `nextflow lint` passes it."""
    run.mkdir()
    for file_name, text in pipeline.files.items():
        (run / file_name).write_text(text, encoding='utf-8')
    for folder in pipeline.output_folders:
        Path(str(pipeline.params[folder])).mkdir(parents=True)
    linted = run_nextflow(run, 'lint', MAIN, CONFIG)
    assert linted.returncode == 0, linted.stdout + linted.stderr
    return run_nextflow(run, '-C', CONFIG, '-q', 'run', MAIN, '-params-file', PARAMS, '-work-dir', 'work',
                        '-output-dir', 'out')
