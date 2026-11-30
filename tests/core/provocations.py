"""One attack per diagnostic code neither a document under tests/core/data/parse nor a fixture family states, as a code
nothing provokes is dead on arrival: each callable of COMPILED raises a SophiosError carrying its code, or
test_lang_parser's census fails."""
# the compiler and API load lazily, so enumerating codes stays cheap
import os
import sys
import tempfile
from pathlib import Path
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any, Final
from unittest import mock

import pytest

from sophios.lang import SophiosError, SophiosErrorCode
from sophios.lang.versions import known
from sophios.lang.sealed import ForeignKind


def _provoke_invalid_inference() -> None:
    """Renamings given while naming conventions are off."""
    from sophios.api.python.workflow import Inference

    Inference(naming_conventions=False, renamings=[('a', 'b')])


def _provoke_workflow_run_failed() -> None:
    """Run a workflow whose runner fails, engine and disk replaced; the raise is collect()'s, through run()."""
    import sophios.api.python._workflow_runtime as runtime
    from sophios.api.python.workflow import RunState, RunStatus

    from .helpers import echo_workflow

    failed = RunStatus(RunState.FAILED, 'the runner exited with status 1', exit_code=1)
    with mock.patch.object(runtime.preflight, 'ready'), \
            mock.patch.object(runtime.cwl_io, 'write_artifacts_to_disk'), \
            mock.patch.object(runtime.local.RunHandle, '_start'), \
            mock.patch.object(runtime.local.RunHandle, 'wait', return_value=failed):
        echo_workflow('provoke').run()


def _provoke_nextflow_output_renamed() -> None:
    """A workflow for a compute service on Nextflow with an output named `Made`, which Nextflow publishes as `_Made`."""
    from sophios.targets import service_pipeline
    from sophios.api.python.tool_builder import CommandLineTool, Inputs, Output, Outputs, cwl
    from sophios.api.python.workflow import Step, Workflow

    make = Step(CommandLineTool('make', Inputs(), Outputs(made=Output(cwl.file, glob='made')))
                .base_command('touch', 'made'))
    workflow = Workflow([make], 'provoke')
    workflow.outputs.Made = make.outputs.made
    service_pipeline(workflow)


def _provoke_site(call: str = 'check', engine: str = 'docker', site: str = 'Machine', **options: Any) -> None:
    """A site's `check` of a one-step workflow, or its `attach` of no run, on a site of the kind `site` that is this
    computer: `ssh` a local `bash`, with no login profile, as the site's own tests make it, and nothing of Sophios
    replaced. `bin` is the empty `runs`, so it holds no runner, and this computer has no Slurm; the problems are raised
    as Sophios raises any error."""
    from sophios import sites
    from sophios.api.python.workflow import Workflow

    from .helpers import adapter_step

    if sys.platform == 'win32':
        pytest.skip('Sophios on Windows itself makes no site (wic062), so no other site code fires there')
    local = mock.patch.object(sites._ssh, '_transport', return_value=['bash', '-c'])
    with tempfile.TemporaryDirectory() as runs, mock.patch.dict(os.environ, {'HOME': runs}), local:
        machine = getattr(sites, site)('ssh://provoke', runs=runs, bin=runs, container_engine=engine)
        if call == 'attach':
            machine.attach('provoke-20261109T000000-00000000')
        raise SophiosError(machine.check(Workflow([adapter_step('touch', filename='empty.txt')], 'provoke'),
                                         **options))


def _provoke_site_unreachable() -> None:
    """No ssh to run: the transport, a command no computer has; on Windows itself, the site is refused when made."""
    from sophios import sites

    with mock.patch.object(sites._ssh, '_transport', return_value=['sophios-no-such-ssh']):
        sites.Machine('ssh://provoke', runs='/r').attach('provoke-20261109T000000-00000000')


def _provoke_cwl_foreign(kind: ForeignKind) -> None:
    """A tool sealed in Nextflow with one item of `kind`, written as CWL."""
    from sophios.cwl.backdoor import artifact_tree
    from sophios.ir.policy import RunPolicy
    from sophios.ir.refusals import NotLowered
    from sophios.ir.resolved import ResolvedStep, ResolvedWorkflow
    from sophios.lang.sealed import ForeignItem, Sealed
    from sophios.wic_types import Tool

    echo = Tool('echo.cwl', {'class': 'CommandLineTool', 'cwlVersion': 'v1.2', 'baseCommand': 'echo',
                             'inputs': {}, 'outputs': {}}).node
    item = ForeignItem(kind, 'directive', 'process', 'a directive')
    step = ResolvedStep('t', 't', replace(echo, sealed=Sealed('nextflow', (), (item,))), (), (), None, None, (), None)
    try:
        artifact_tree(ResolvedWorkflow('root', (), (), (step,), (), (), None, RunPolicy(), True, None))
    except NotLowered as refused:
        raise SophiosError(refused.diagnostics) from refused


#: Codes neither a parsed document nor a fixture family states: each callable raises SophiosError carrying its code.
COMPILED: Final[dict[SophiosErrorCode, Callable[[], object]]] = {
    SophiosErrorCode.UNKNOWN_LANG_VERSION: partial(known, '9.9.9'),
    SophiosErrorCode.INVALID_INFERENCE: _provoke_invalid_inference,
    SophiosErrorCode.WORKFLOW_RUN_FAILED: _provoke_workflow_run_failed,
    SophiosErrorCode.NEXTFLOW_OUTPUT_RENAMED: _provoke_nextflow_output_renamed,
    SophiosErrorCode.SITE_UNREACHABLE: _provoke_site_unreachable,
    SophiosErrorCode.SITE_RUNNER: _provoke_site,
    SophiosErrorCode.SITE_RUN_UNKNOWN: partial(_provoke_site, 'attach'),
    # touch's container on a Podman machine, under Nextflow.
    SophiosErrorCode.SITE_NEXTFLOW_CONTAINER: partial(_provoke_site, engine='podman', target='nextflow'),
    # touch declares no memory.
    SophiosErrorCode.SITE_DEFAULT_MEMORY: _provoke_site,
    SophiosErrorCode.SITE_SLURM: partial(_provoke_site, site='Slurm'),
    SophiosErrorCode.CWL_FOREIGN_EXPRESSION: partial(_provoke_cwl_foreign, ForeignKind.EXPRESSION),
    SophiosErrorCode.CWL_FOREIGN_FEATURE: partial(_provoke_cwl_foreign, ForeignKind.TOOL_FEATURE),
    SophiosErrorCode.CWL_FOREIGN_PROCESS: partial(_provoke_cwl_foreign, ForeignKind.PROCESS),
}


def _provoke_nextflow_refusal(code: SophiosErrorCode) -> None:
    """The first root of tests/core/data/nextflow/refused, or example of tests/core/data/examples, whose statement
    names `code` among the Nextflow back door's refusals of it, compiled under the policy it states and refused;
    raised as Sophios raises any error."""
    from sophios.ir.policy import RunPolicy
    from sophios.ir.refusals import NotLowered

    from .cases import case_dirs
    from .helpers import examples, nextflow_root, stated, stated_policy

    roots = []
    for family in case_dirs('nextflow/refused', 'roots'):
        directory, expected = family.values
        roots += [(directory / name, RunPolicy()) for name, codes in expected['roots'].items() if str(code) in codes]
    for example in examples():
        folder = example.values[0]
        if str(code) in stated(folder).get('refused', {}).get('nextflow', []):
            roots.append((folder / 'workflow.wic', stated_policy(folder)))
    for root, policy in roots:
        refused = nextflow_root(root, policy)
        if isinstance(refused, NotLowered):
            raise SophiosError(refused.diagnostics)


def _provoke_cwl_refusal(code: SophiosErrorCode) -> None:
    """The first example of tests/core/data/examples whose statement names `code` among the CWL back door's refusals
    of it, compiled and refused; raised as Sophios raises any error."""
    from sophios.ir.refusals import NotLowered

    from .helpers import example_workflow, examples, stated

    for example in examples():
        folder = example.values[0]
        if str(code) in stated(folder).get('refused', {}).get('cwl', []):
            with tempfile.TemporaryDirectory() as directory:
                try:
                    example_workflow(folder, Path(directory) / 'example').compile(target='cwl')
                except NotLowered as refused:
                    raise SophiosError(refused.diagnostics) from refused


COMPILED[SophiosErrorCode.CWL_NUMBER_WIDTH] = partial(_provoke_cwl_refusal, SophiosErrorCode.CWL_NUMBER_WIDTH)

#: The Nextflow codes a fixture states by name, which provoke themselves.
_STATED_NEXTFLOW: Final = (SophiosErrorCode.NF_WHEN_SUBSET, SophiosErrorCode.NF_CONDITIONAL_CALL)

COMPILED.update({code: partial(_provoke_nextflow_refusal, code) for code in SophiosErrorCode
                 if code.value.startswith('nf-s') and code not in _STATED_NEXTFLOW})
