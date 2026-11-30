"""The compiler, judged on example workflows in files: each example of tests/core/data/examples compiles to the CWL its
expected.yaml states (test_fixtures.py runs it); each example of tests/core/data/compiler compiles, or is refused, as
its expected.yaml states."""
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from sophios.compiler import CompileSettings
from sophios.targets import compile_source, resolved_view
from sophios.cwl.backdoor.io import write_artifacts_to_disk
from sophios.frontdoor import bundle_from_disk
from sophios.ir.backdoor import apply
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import bind
from sophios.lang.diagnostics import SophiosError
from sophios.ir.inputs import output_target_inputs
from sophios.nextflow.backdoor import NEXTFLOW
from sophios.targets import target
from sophios.lang.aliases import Yaml
from sophios.wic_types import StepId, Tool, Tools

from .cases import DATA, diagnostic, match
from .helpers import example_workflow, examples, stated, stated_policy
from .hermetic import cwl_tree
from .synthetic_tools import SYNTHETIC_NS, SYNTHETIC_TOOLS


@pytest.mark.fast
@pytest.mark.parametrize('folder', [example for example in examples()
                                    if 'cwl' not in stated(example.values[0]).get('refused', {})])
def test_an_example_compiles_to_the_cwl_it_states(folder: Path, tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Each example's `compiled` states its CWL's requirements and, step by step in order, what each step reads from
    another step or a workflow input, how it scatters and when it runs: a compiler that reversed a list of sources
    would reverse it for every runner, so only a stated document catches it."""
    workflow = example_workflow(folder, tmp_path / 'example')
    monkeypatch.chdir(tmp_path / 'example')
    cwl = workflow.compile(policy=stated_policy(folder)).cwl_workflow
    expected = stated(folder)['compiled']
    steps = {step['id']: step for step in cwl['steps']}
    assert list(steps) == list(expected['steps'])
    assert match(expected, {**cwl, 'steps': steps, 'requirements': cwl.get('requirements', {})})


def _tools(directory: Path) -> Tools:
    """The synthetic tools, each tool beside the example under its stem, and each in a folder beside it under that
    folder's name as its namespace, read from its file as discovery reads it; a `.wic` in such a folder is indexed
    by its place, as discovery indexes one on a tool search path, and read when a step runs it."""
    return {**SYNTHETIC_TOOLS, **{
        StepId(path.stem, SYNTHETIC_NS if path.parent == directory else path.parent.name): Tool(
            str(path), yaml.safe_load(path.read_text(encoding='utf-8')),
            from_file=True)
        for path in [*directory.glob('*.cwl'), *directory.glob('*/*.cwl')]},
        **{StepId(path.stem, path.parent.name): Tool(str(path)) for path in directory.glob('*/*.wic')}}


def _written(directory: Path) -> dict[str, Any]:
    """Every file written in `directory`, read as YAML."""
    return {path.name: yaml.safe_load(path.read_text(encoding='utf-8'))
            for path in sorted(directory.iterdir(), key=lambda path: path.name)}


def _compiled_as_stated(folder: Path, root: str, expected: Yaml, out: Path) -> None:
    """The root `.wic` of the example `folder`, compiled as the command line reads it, checked against `expected`;
    what it writes goes into `out`."""
    others = {'global': {path.stem: path for path in folder.glob('*.wic') if path.name != root}}
    bundled = bundle_from_disk(folder / root, others, _tools(folder))
    options = replace(CompileSettings(), **expected.get('options', {}))
    if 'refused' in expected:
        with pytest.raises(SophiosError) as caught:
            compile_source(bundled, options)
        assert match(expected['refused'], [diagnostic(found) for found in caught.value.diagnostics]), root
        return
    result = compile_source(bundled, options)
    notes = [*result.diagnostics, *target('cwl').lower(resolved_view(result)).notes]
    assert match(expected.get('notes', []), [diagnostic(found) for found in notes]), root
    write_artifacts_to_disk(cwl_tree(result), out, output_targets=output_target_inputs(resolved_view(result)))
    if 'nextflow' in expected:
        job = folder / 'job.yml'
        values = yaml.safe_load(job.read_text(encoding='utf-8')) if job.exists() else {}
        applied = apply(bind(resolved_view(result), values={name: value for name, value in values.items()
                                                            if name in cwl_tree(result).cwl['inputs']}), NEXTFLOW)
        refusals = []
        if isinstance(applied, NotLowered):
            refusals = [{'step': found.locator and found.locator.step, 'code': found.code.name}
                        for found in applied.diagnostics]
        assert match(expected['nextflow'], refusals), (root, refusals)


@pytest.mark.fast
@pytest.mark.parametrize('folder', [pytest.param(path, id=path.name)
                                    for path in sorted((DATA / 'compiler').iterdir()) if path.is_dir()])
def test_a_compiler_example_compiles_as_it_states(folder: Path, tmp_path: Path) -> None:
    """Each root `.wic` of a directory of tests/core/data/compiler, compiled as the command line reads it (the tools
    and workflows beside it, and the synthetic tools) under the compile `options` it states, is `refused` with the
    diagnostics stated, by code, severity, step and port; or compiles with exactly the `notes` stated, writes the
    files `written` states into one directory shared by every root, so a root that overwrote another's file fails it,
    as the `files` named for the root and no others; and, where `nextflow` is stated, is refused by the Nextflow
    target, given the values the directory's `job.yml` holds for its inputs, as it states, by step and code."""
    out = tmp_path / 'out'
    out.mkdir()
    roots: dict[str, Yaml] = stated(folder)
    for root, expected in roots.items():
        _compiled_as_stated(folder, root, expected, out)
    written = _written(out)
    for root, expected in roots.items():
        stem = Path(root).stem
        mine = [name for name in written if name.split('~')[0] in (f'{stem}.cwl', stem, f'{stem}_inputs.yml')]
        assert 'files' not in expected or mine == expected['files'], root
        assert match(expected.get('written', {}), written), root
