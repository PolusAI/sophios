"""The sites, `sophios.sites.Machine` and `Slurm`, walked through with a local `bash` for `ssh [user@]host`, and on
Slurm a fake Slurm (`fake_slurm`): the two things these tests replace."""
from collections.abc import Callable, Iterator
from functools import partial
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sysconfig
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

import sophios
from sophios import sites
from sophios.api.python import Step, Tool, Workflow, types
from sophios.api.python.legacy import (
    CommandLineTool,
    Input as LegacyInput,
    Inputs as LegacyInputs,
    Output as LegacyOutput,
    Outputs as LegacyOutputs,
    cwl,
)
from sophios.diagnostics import Code, Severity, SophiosError
from sophios.runners import Cwltool, Nextflow, RunConfig, Runner, SlurmSettings, Toil
from sophios.runtime import backends
from sophios.runtime.status import RunState
from sophios.sites import _run, _site, _ssh, _states
from sophios.sites._states import Decision

from . import fake_slurm
from .helpers import ADAPTERS, adapter_step, live_workflow_wic, observed
from .test_sites_unit import _HOSTILE, _HOSTILE_FOLDER, _build_clt_tool, _fake_slurm, _gpu, _local  # noqa: F401

_RUNS = 'Runs.of_a-site+0/runs'
type _Kind = type[sites.Machine | sites.Slurm]
type _WfInputs = tuple[Workflow, dict[str, Any]]


def _wf_step(
    name: str,
    *command: str,
    source: str | None = None,
    kind: str = 'File',
    tool: Callable[[CommandLineTool], CommandLineTool] = lambda clt: clt,
) -> _WfInputs:
    built = _build_clt_tool(name, *command, has_source=source is not None, kind=kind, tool=tool)
    if source is not None:
        port_t = types.File() if kind == 'File' else types.Dir()
        wf_in = types.Inputs(**{f'{name}_source': port_t})
        step = Step(built(source=getattr(wf_in, f'{name}_source')), name=name)
        inputs: dict[str, Any] = {f'{name}_source': source}
    else:
        wf_in = types.Inputs()
        step = Step(built(), name=name)
        inputs = {}
    return Workflow('site', inputs=wf_in, steps=[step], outputs=types.Outputs(out=step.outputs.out)), inputs


_COPY = partial(_wf_step, 'copy', 'cat', source='data/in.txt')


def _fill_tool() -> Tool:
    in_ports = LegacyInputs(output=LegacyInput(cwl.directory, position=1))
    out_ports = LegacyOutputs(output=LegacyOutput(cwl.directory, glob='$(inputs.output.basename)'))
    clt = (
        CommandLineTool('fill', in_ports, out_ports)
        .base_command('sh', '-c', 'echo filled > "$0/made.txt"')
        .stage(in_ports.output, writable=True)
    )
    return Tool.from_clt(clt)


def _filled(folder: str = 'masks') -> _WfInputs:
    copy_t = _build_clt_tool('copy', 'cat', has_source=True)
    fill_t = _fill_tool()
    wf_in = types.Inputs(copy_source=types.File(), fill_output=types.Dir())
    s_copy = Step(copy_t(source=wf_in.copy_source), name='copy')
    s_fill = Step(fill_t(output=wf_in.fill_output), name='fill')
    wf = Workflow(
        'site',
        inputs=wf_in,
        steps=[s_copy, s_fill],
        outputs=types.Outputs(out=s_copy.outputs.out, masks=s_fill.outputs.output),
    )
    return wf, {'copy_source': 'data/in.txt', 'fill_output': folder}


def _scattered(folders: list[str]) -> _WfInputs:
    fill_t = _fill_tool()
    wf_in = types.Inputs(fill_output=types.List(types.Dir()))
    mapped = Step.map(
        wf_in.fill_output,
        lambda item: Step(fill_t(output=item), name='fill'),
        name='fill_map',
    )
    wf = Workflow('site', inputs=wf_in, steps=[mapped], outputs=types.Outputs(masks=mapped.outputs.output))
    return wf, {'fill_output': folders}


def _touch() -> _WfInputs:
    return Workflow('site', steps=[adapter_step('touch', filename='empty.txt')]), {}


def _live() -> _WfInputs:
    with tempfile.TemporaryDirectory(prefix='sophios-site-live-') as scratch:
        wic_path = live_workflow_wic(Path(scratch), 'site')
        return Workflow.load(wic_path, search_dirs=(ADAPTERS,)), {}


def _end(folder: Path) -> None:
    """End every process group whose command line names `folder`."""
    listed = subprocess.run(['ps', '-ax', '-o', 'pgid=,args='], capture_output=True, text=True, check=False).stdout
    groups = {int(line.split(None, 1)[0]) for line in listed.splitlines() if f'{folder}/' in line}
    for group in groups - {os.getpgid(0)}:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.fixture(name='site')
def _site_folder(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[Path]:
    """Isolated remote project folder (`data/in.txt`, `results/`, `bin/`) with `POLL=0.5`."""
    monkeypatch.chdir(tmp_path_factory.mktemp('here'))
    monkeypatch.setattr(_run, 'POLL', 0.5)
    for folder in ('data', 'results', 'bin'):
        (tmp_path / folder).mkdir()
    (tmp_path / 'data' / 'in.txt').write_text('hello\n', encoding='utf-8')
    scripts_dir = Path(os.environ['SOPHIOS_TOIL_ENV']) / \
        'bin' if 'SOPHIOS_TOIL_ENV' in os.environ else Path(sysconfig.get_path('scripts'))
    for name in (Toil.name, '_toil_worker', Cwltool.name):
        src_bin = scripts_dir / name if (scripts_dir / name).exists() else Path(sysconfig.get_path('scripts')) / name
        if src_bin.exists():
            (tmp_path / 'bin' / name).symlink_to(src_bin)
    if request.node.get_closest_marker('nextflow'):
        (tmp_path / 'bin' / Nextflow.name).symlink_to(shutil.which(Nextflow.name) or Nextflow.name)
    try:
        with _local():
            yield tmp_path
    finally:
        _end(tmp_path)


def _settled(slurm: Path) -> list[dict[str, Any]]:
    for _ in range(600):
        if all('end' in job for job in fake_slurm.jobs(slurm)):
            return fake_slurm.jobs(slurm)
        time.sleep(0.1)
    raise AssertionError(f'a job of the fake Slurm has not ended: {fake_slurm.jobs(slurm)}')


def _at(kind: _Kind, site: Path, **settings: Any) -> sites.Machine | sites.Slurm:
    return kind('ssh://localhost', **{'runs': str(site / 'runs'), 'bin': str(site / 'bin'), **settings})


_machine = partial(_at, sites.Machine)
_slurm_site = partial(_at, sites.Slurm)


def _gnu_stat(site: Path) -> Path:
    real = shutil.which('stat') or 'stat'
    gnu = subprocess.run([real, '-c', '%Y', '.'], capture_output=True, check=False).returncode == 0
    (site / 'gnu').mkdir()
    (site / 'gnu' / 'stat').write_text(
        f"""#!/bin/sh
if [ "$1" = -c ] && [ "$3" = exit ] && [ -e exit ] && [ ! -e missed ]; then : > missed; exit 1; fi
if [ "$1" = -c ]; then exec {real} {'-c %Y' if gnu else '-f %m'} "$3"; fi
if [ -e "$3" ]; then printf '  File: "%s"\\n    ID: 0 Namelen: 255\\n' "$3"; fi
exit 1
""",
        encoding='utf-8',
    )
    (site / 'gnu' / 'stat').chmod(0o755)
    return site / 'gnu'


def _answering(folder: Path, status: int = 0, **replies: str) -> None:
    folder.mkdir(exist_ok=True)
    for name, line in replies.items():
        program = folder / (Toil.name if name == 'toil' else name)
        program.write_text(f'#!/bin/sh\necho {shlex.quote(line)}\nexit {status}\n', encoding='utf-8')
        program.chmod(0o755)


def _job_line(site: Path, runner: Runner, slurm: bool = False, **engine: str) -> tuple[list[str], str, Any]:
    _answering(
        site / 'fakes',
        toil='toil-cwl-runner 9.5.0',
        cwltool='/x/cwltool 3.1.20241217163858',
        nextflow='nextflow version 26.4.2.1',
    )
    wf, inputs = _COPY(tool=_gpu if slurm else lambda clt: clt)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('SBATCH_ACCOUNT', 'lab')
        config = RunConfig('results').relative_to(str(site)).slurm_settings(SlurmSettings(time='1:00:00'))
        diags, record, files = (_slurm_site if slurm else _machine)(site, bin=str(site / 'fakes'), **engine)._prepare(
            wf, config, runner.target, runner, inputs
        )
    assert files, diags
    line = [word.replace(record['id'], '<id>') for word in shlex.split(files['job.sh'].splitlines()[-1])]
    return line[1:line.index('|')], files.get('nextflow_site/nextflow.config', ''), record


_PASSED = [
    (on_slurm, kind, flags)
    for on_slurm in (False, True)
    for kind, flags in [
        (Cwltool, ('--disable-pull', '--quiet', '--timestamps')),
        (Toil, ('--targetTime', '1', '--disable-pull')),
        (Nextflow, ('-resume', '-name', 'x')),
    ]
]


@pytest.mark.parametrize(('on_slurm', 'kind', 'flags'), _PASSED)
def test_a_site_refuses_the_options_its_job_sets_and_puts_every_other_flag_into_it(
    site: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    on_slurm: bool,
    kind: type[Runner],
    flags: tuple[str, ...],
) -> None:
    """Every option set by `job.sh` or `nextflow.config` (except `--maxJobs`/`--clean`) is refused from user flags."""
    if on_slurm:
        request.getfixturevalue('slurm')
    machine = (sites.Slurm if on_slurm else sites.Machine)('ssh://h', runs='/r')

    def is_refused(option: str) -> bool:
        try:
            machine._read(kind(option, '1'))
        except ValueError as error:
            return f'sets {option} itself' in str(error)
        return False

    line, config, _ = _job_line(site, kind(), on_slurm)
    assert line[0] == f'{site}/fakes/{kind.name}'
    assert not (on_slurm and kind is Cwltool) or line == _job_line(site, kind(), container_engine='singularity')[0]
    options = {word.partition('=')[0] for word in line[1:] if word.startswith('-')}
    block = {
        f'-{scope}.{name}'
        for scope, settings in re.findall(r'^(\w+) \{\n((?:    .*\n)+)\}$', config, re.M)
        for name in re.findall(r'^    (\w+) =', settings, re.M)
    }
    assert {option for option in options | block if is_refused(option)} == (options | block) - {'--maxJobs', '--clean'}
    assert not is_refused('--brandNew') and not is_refused('-process.brandNew')
    with_flags, _, record = _job_line(site, kind(*flags), on_slurm)
    assert (record['flags'], record['sophios'], record['site']) == (
        list(flags),
        sophios.__version__,
        type(machine).__name__,
    )
    assert any(
        with_flags[at: at + len(flags)] == list(flags) and with_flags[:at] + with_flags[at + len(flags):] == line
        for at in range(len(with_flags))
    )
    launch = type(backends.backend(kind())).launch
    monkeypatch.setattr(
        type(backends.backend(kind())),
        'launch',
        lambda self, req: backends.Launch((*launch(self, req).argv, '--brandNew'), {}, None, ''),
    )
    monkeypatch.setattr(type(machine), '_block', lambda self, run, parsed, runner: {'process': {'brandNew': '1'}})
    assert is_refused('--brandNew') and is_refused('-process.brandNew')


@pytest.mark.fast
@pytest.mark.needs_cwltool
@pytest.mark.parametrize(
    ('site_kind', 'kind'),
    [
        *((site_kind, kind) for site_kind in (sites.Machine, sites.Slurm) for kind in (Toil, Cwltool)),
        pytest.param(sites.Machine, Nextflow, marks=pytest.mark.nextflow),
    ],
)
def test_each_name_a_runner_gives_an_option_the_site_sets_or_reads_is_that_option(
    tmp_path: Path,
    site_kind: _Kind,
    kind: type[Runner],
) -> None:
    """Every alias the runner's own CLI parser gives a site-owned option is recognized identically."""
    machine = site_kind('ssh://h', runs='/r')

    def taken(name: str) -> bool:
        try:
            _, parsed = machine._read(kind(name, '1'))
        except ValueError as error:
            return 'a site sets' in str(error)
        return any(source == name for _, source in parsed.values())

    if kind is Nextflow:
        help_out = subprocess.run(
            [shutil.which(Nextflow.name) or Nextflow.name, 'run', '-h'],
            capture_output=True,
            text=True,
            check=True,
            cwd=tmp_path,
        ).stdout
        names = [found.split(', ') for found in re.findall(r'^ {4}(-[\w.-]+(?:, -[\w.-]+)*)\s*$', help_out, re.M)]
    elif kind is Toil:
        from toil.common import addOptions
        from toil.cwl.cwltoil import ArgParser

        parser = ArgParser(allow_abbrev=False)
        addOptions(parser, jobstore_as_flag=True, cwl=True)
        names = [list(action.option_strings) for action in parser._actions]
    else:
        from cwltool.argparser import arg_parser

        names = [list(action.option_strings) for action in arg_parser()._actions]
    groups = [group for group in names if any(map(taken, group))]
    assert groups and all(all(map(taken, group)) for group in groups), groups


def _taken(site: Path, ended: bool, made: bool = False) -> None:
    if made:
        (site / 'results' / 'p1').mkdir()
    other = site / 'runs' / 'site-20261109T000000-00000001'
    other.mkdir(parents=True)
    (other / 'run.json').write_text(
        json.dumps({'id': other.name, 'outdir': [str(site / 'results' / 'p1'), '']}),
        encoding='utf-8',
    )
    (other / 'out').symlink_to(site / 'results' / 'p1')
    if ended:
        (other / 'exit').write_text('1\n', encoding='utf-8')


_PROBLEMS: list[Any] = [
    (
        partial(_wf_step, 'copy', 'cat', source='data/gone.txt'),
        'cwl',
        'results',
        {'bin': 'data/empty'},
        lambda s: (s / 'results' / 'x').touch(),
        [Code.E401, Code.E402, Code.E401],
        '',
    ),
    *(
        (partial(_wf_step, 'copy', 'cat', source=path), 'cwl', 'results', {}, None, codes, '')
        for path, codes in [('~/in.txt', [Code.E401]), ('$HOME/in.txt', [Code.E401]), ('data/../data/in.txt', [])]
    ),
    (_COPY, 'cwl', None, {}, None, [Code.E401], 'relative_to'),
    (
        _live,
        'cwl',
        None,
        {'container_engine': 'no-such-engine'},
        None,
        [Code.E404, Code.E402],
        '',
    ),
    *(
        (
            builder,
            'nextflow',
            None,
            {'bin': 'data/empty', 'container_engine': engine},
            None,
            [Code.E402, *extra_codes],
            '',
        )
        for builder, engine, extra_codes in (
            (_touch, 'podman', [Code.E404]),
            (partial(_wf_step, 'say', 'true'), 'podman', []),
            (_touch, 'docker', []),
            (_touch, 'singularity', []),
        )
    ),
    *(
        (partial(_filled, folder), target, 'results', {}, None, codes, token)
        for target in ('cwl', 'nextflow')
        for folder, codes, token in [
            ('masks', [], ''),
            *((name, [Code.E401], 'not one folder name') for name in ('seg/p1', '..', 'masks/')),
            *((path, [Code.E401], 'the path') for path in ('/lab/masks', 'file:///lab/masks')),
        ]
    ),
    *(
        (partial(_scattered, folders), target, 'results', {}, None, [Code.E401] * 2, token)
        for target in ('cwl', 'nextflow')
        for folders, token in [(['m1', 'm2'], 'in a list'), (['/l/1', '/l/2'], 'the path')]
    ),
    (
        partial(_wf_step, 'list', 'ls', source='data/../data', kind='Directory'),
        'cwl',
        'data/../data/masks',
        {},
        None,
        [Code.E401],
        'the folder input',
    ),
    (
        partial(_wf_step, 'copy', 'cat', source='/etc/hosts'),
        'cwl',
        None,
        {'bin': 'data/empty'},
        lambda s: _answering(s / 'data' / 'empty', uname='CYGWIN_NT', toil='toil-cwl-runner 9.4.9'),
        [Code.E503, Code.E402],
        'is 9.4.9',
    ),
    (
        _touch,
        'cwl',
        None,
        {'bin': 'data/empty', 'container_engine': 'broken'},
        lambda s: _answering(s / 'data' / 'empty', 1, broken='daemon down', toil='no Java'),
        [Code.E402, Code.E402],
        '(no Java)',
    ),
    (_COPY, 'cwl', 'results', {}, lambda s: (s / 'data' / 'in.txt').chmod(0), [Code.E401], 'may not read'),
    *(
        (_COPY, 'cwl', folder, {}, partial(_taken, ended=ended), [], '')
        for folder, ended in [('results/p1', True), ('results/p2', False)]
    ),
    *(
        (_COPY, 'cwl', folder, settings, setup_fn, [Code.E401], token)
        for folder, settings, setup_fn, token in [
            ('nowhere/p1', {}, None, 'does not exist'),
            ('results/p1', {}, lambda s: (s / 'results' / 'p1').touch(), 'exists and is not'),
            ('results/p1', {}, partial(_taken, ended=False), 'is used by run'),
            ('results', {}, partial(_taken, ended=False), 'is used, around'),
            ('results/p1/q', {}, partial(_taken, ended=False, made=True), 'is used, inside'),
            ('results/p1', {}, lambda s: (s / 'results').chmod(0o500), 'you can write'),
            ('results/link', {}, lambda s: (s / 'results' / 'link').symlink_to(s / 'bin'), 'a link'),
            ('results', {}, lambda s: (s / 'runs').mkdir(mode=0o500), 'its runs'),
            ('runs/.images', {}, lambda s: (s / 'runs').mkdir(), 'runs='),
            ('results', {'runs': 'results/runs'}, None, 'runs='),
        ]
    ),
    (
        _COPY,
        'cwl',
        'results',
        {
            'kind': sites.Slurm,
            'bin': 'data/empty',
            'broken': 'sacct',
            'env': {
                'SBATCH_CLUSTERS': 'other',
                'SLURM_CLUSTERS': 'other',
                'SBATCH_TIMELIMIT': '0',
                'SBATCH_ACCOUNT': "a'b\nc",
            },
        },
        None,
        [Code.E402, *[Code.E403] * 5],
        'sacct',
    ),
    (_COPY, 'cwl', 'results', {'kind': sites.Slurm, 'broken': 'sinfo'}, None, [Code.E403], 'sinfo'),
]
_PROBLEMS = [
    pytest.param(*row, marks=pytest.mark.nextflow) if row[1] == 'nextflow' and not row[5] else row
    for row in _PROBLEMS
]


@pytest.mark.parametrize(('workflow_fn', 'target', 'folder', 'settings', 'setup_fn', 'codes', 'token'), _PROBLEMS)
def test_check_finds_every_problem_at_once_and_writes_nothing_and_submit_raises_them(
    site: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    workflow_fn: Callable[[], _WfInputs],
    target: str,
    folder: str | None,
    settings: dict[str, Any],
    setup_fn: Callable[[Path], object] | None,
    codes: list[Code],
    token: str,
) -> None:
    """`site.check` reports all workflow, path, runner, engine, and Slurm errors at once without mutating files."""
    (site / 'data' / 'empty').mkdir()
    for shell in ('~', '$HOME'):
        (site / shell).mkdir()
        (site / shell / 'in.txt').touch()
    _answering(site / 'data' / 'empty', docker='', singularity='')
    options = dict(settings)
    state = request.getfixturevalue('slurm') if options.pop('kind', None) is sites.Slurm else None
    if state is not None:
        (state / 'broken').write_text(options.pop('broken', ''), encoding='utf-8')
    for name, value in options.pop('env', {}).items():
        monkeypatch.setenv(name, value)
    machine = (_machine if state is None else _slurm_site)(
        site,
        **{name: str(site / value) if name in ('bin', 'runs') else value for name, value in options.items()},
    )
    if setup_fn is not None:
        setup_fn(site)
    config = None if folder is None else RunConfig(folder).relative_to(str(site))
    (wf, inputs), before = workflow_fn(), sorted(site.rglob('*'))
    diags = machine.check(wf, config, inputs=inputs, target=target)
    assert sorted(d.code for d in diags if d.severity is Severity.ERROR) == sorted(codes), diags
    assert token in ' '.join(d.message for d in diags)
    if codes:
        with pytest.raises(SophiosError) as caught:
            machine.submit(wf, config, inputs=inputs, target=target)
        assert sorted(d.code for d in caught.value.diagnostics if d.severity is Severity.ERROR) == sorted(codes)
    assert sorted(site.rglob('*')) == before and not (state and fake_slurm.jobs(state))


def _linked(site: Path) -> None:
    (site / 'void').mkdir()
    (site / 'results').rmdir()
    (site / 'results').symlink_to(site / 'void')


@pytest.mark.parametrize('kind', [sites.Machine, sites.Slurm])
@pytest.mark.parametrize('late', [lambda site: (site / 'results' / 'late.txt').touch(), _linked])
def test_an_outputs_folder_must_still_be_missing_or_empty_when_the_run_starts(
    site: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    late: Callable[[Path], None],
    kind: _Kind,
) -> None:
    """If `outdir` becomes non-empty or a symlink between `check` and `_start`, `submit` fails with `E503`."""
    slurm = request.getfixturevalue('slurm') if kind is sites.Slurm else None
    start = _site._Site._start

    def later(self: _site._Site, run: str, record: Any, files: Any) -> str:
        late(site)
        return start(self, run, record, files)

    monkeypatch.setattr(_site._Site, '_start', later)
    wf, inputs = _COPY()
    with pytest.raises(SophiosError) as caught:
        _at(kind, site).submit(wf, RunConfig('results').relative_to(str(site)), inputs=inputs)
    failed, *_, follow = caught.value.diagnostics
    assert (failed.code, follow.code) == (Code.E503,) * 2 and 'no longer' in failed.message
    assert f'{kind.__name__}(' in follow.message and '.attach(' in follow.message and not (site / 'runs').exists()
    assert not list(Path.cwd().iterdir()) and not (slurm and fake_slurm.jobs(slurm))


def test_of_two_runs_started_into_one_outputs_folder_one_takes_it_and_the_other_never_starts(
    site: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent submissions into one `outdir` let one win while claiming the second `none` with `E401`."""
    config = RunConfig('results/shared').relative_to(str(site))
    start = _site._Site._start
    taken: list[sites.Run] = []
    sent: list[str] = []

    def call(url: str, script: str) -> bytes:
        sent.append(script)
        return _ssh._call(url, script)

    monkeypatch.setattr(_site, '_call', call)
    copy_wf, copy_in = _COPY()

    def later(self: _site._Site, run: str, record: Any, files: Any) -> str:
        monkeypatch.setattr(_site._Site, '_start', start)
        taken.append(_machine(site).submit(copy_wf, config, inputs=copy_in))
        return start(self, run, record, files)

    monkeypatch.setattr(_site._Site, '_start', later)
    fail_wf, fail_in = _wf_step('fail', 'sh', '-c', 'exit 3')
    with pytest.raises(SophiosError) as caught:
        _machine(site).submit(fail_wf, config, inputs=fail_in)
    (other,), (used,) = taken, caught.value.diagnostics
    assert used.code is Code.E401 and f'by run {other.id}, which has not ended' in used.message
    (never,) = [folder.name for folder in (site / 'runs').iterdir() if folder.name != other.id]
    assert os.readlink(site / 'runs' / never / 'leader') == 'none'
    assert other.wait(timeout=120).state is RunState.COMPLETED, other.logs()
    ended = _machine(site).attach(never).status()
    assert (ended.state, ended.outputs) == (RunState.FAILED, None) and 'taken by another run' in str(ended.reason)
    assert os.listdir(site / 'results' / 'shared') == ['out.txt'] and not (site / 'runs' / never / 'exit').exists()
    (site / 'runs' / other.id / 'reason').write_text('stopped', encoding='utf-8')
    late = _machine(site).attach(other.id).status()
    assert (late.state, late.reason, late.exit_code, late.outputs) == (RunState.FAILED, 'stopped', 0, None)
    assert not [
        script
        for script in sent
        if any(name in script for name in ('SBATCH', 'sbatch', 'squeue', 'sacct', 'sinfo', 'scancel', 'slurm'))
    ]
    with pytest.raises(SophiosError, match=re.escape('attach to it with Machine(')) as refused:
        sites.Slurm('ssh://localhost', runs=str(site / 'runs')).attach(other.id)
    assert [d.code for d in refused.value.diagnostics] == [Code.E503]


def test_every_value_a_user_gives_reaches_the_runner_as_one_word(
    site: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hostile paths, flags, and engine names reach the runner unexpanded as single argv words."""
    (site / '.bash_profile').write_text('export TOIL_SETTING_OF_YOURS=1 PYTHONPATH=/yours\n', encoding='utf-8')
    monkeypatch.setenv('HOME', str(site))
    there, recording = site / _HOSTILE, site / 'recording'
    for made in (there / 'data', there / 'out', there / 'other', recording):
        made.mkdir(parents=True)
    (there / 'data' / f'{_HOSTILE}.txt').write_text('hello\n', encoding='utf-8')
    (recording / Toil.name).write_text(
        '#!/bin/sh\n[ "$1" = --version ] && { echo 9.5.0; exit 0; }\n'
        'printf "%s\\0" "$@" > argv\nenv -0 > env\n'
        'while [ ! -e go ]; do sleep 0.1; done\n',
        encoding='utf-8',
    )
    (recording / Toil.name).chmod(0o755)
    machine = _machine(site, bin=str(recording), container_engine=_HOSTILE)
    workflow, inputs = _wf_step('copy', 'cat', source=f'data/{_HOSTILE}.txt')
    config = RunConfig(f'out/{_HOSTILE_FOLDER}').relative_to(str(there))
    run = machine.submit(workflow, config, inputs=inputs, runner=Toil('--writeLogs', _HOSTILE))
    folder = site / 'runs' / run.id
    while not (folder / 'env').exists():
        assert run.status().state in (RunState.QUEUED, RunState.RUNNING), run.logs()
        time.sleep(0.1)
    assert run.status().state is RunState.RUNNING
    with pytest.raises(TimeoutError, match=run.id):
        run.wait(timeout=0.5)
    other = site / 'runs' / f'{run.id[:-8]}{"0" * 8 if run.id[-8:] != "0" * 8 else "1" * 8}'
    other.mkdir()
    (other / 'run.json').write_text(
        json.dumps({**run._record, 'id': other.name, 'outdir': [str(there / 'other'), "the run's own folder"]}),
        encoding='utf-8',
    )
    (other / 'leader').symlink_to(os.readlink(folder / 'leader'))
    assert machine.attach(other.name).status().state is RunState.FAILED
    (folder / 'go').touch()
    assert run.wait(timeout=60).state is RunState.COMPLETED, run.logs()
    env = dict(line.split('=', 1) for line in (folder / 'env').read_text(encoding='utf-8').split('\0') if '=' in line)
    assert (env['PYTHONNOUSERSITE'], env['TOIL_HISTORY']) == ('1', 'False') and env['PATH'].startswith(f'{recording}:')
    assert not {name for name in env if name.startswith(('TOIL_SETTING', 'PYTHONPATH'))}
    argv = (folder / 'argv').read_text(encoding='utf-8').split('\0')[:-1]
    assert argv[argv.index('--outdir') + 1] == str(there / 'out' / _HOSTILE_FOLDER)
    assert argv[argv.index('--user-space-docker-cmd') + 1] == _HOSTILE
    assert argv[-4:] == ['--writeLogs', _HOSTILE, f'{folder}/site.cwl', f'{folder}/site_inputs.yml']
    assert not list(site.rglob('PWNED')) and not list(Path.cwd().rglob('PWNED'))


@pytest.mark.parametrize('runner', [Toil(), Cwltool(), pytest.param(Nextflow(), marks=pytest.mark.nextflow)])
def test_under_singularity_a_machine_writes_each_runners_engine_and_image_cache(
    site: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner: Runner,
) -> None:
    """Singularity sites configure `SINGULARITY_CACHEDIR`/`APPTAINER_CACHEDIR` and runner-specific cache directories."""
    images = site / 'runs' / '.images'
    backend = type(backends.backend(Cwltool() if runner.target == 'cwl' else runner))
    write = backend.write

    def written(self: Any, lowered: Any, basepath: Path, **settings: Any) -> Any:
        (basepath / 'crlf.txt').write_bytes(b'a\rb\r\n')
        return write(self, lowered, basepath, **settings)

    monkeypatch.setattr(backend, 'write', written)
    wf, inputs = _COPY()
    _, _, files = _machine(site, container_engine='singularity')._prepare(
        wf, RunConfig('results').relative_to(str(site)), runner.target, runner, inputs
    )
    job = files['job.sh']
    assert f'export SINGULARITY_CACHEDIR=${{SINGULARITY_CACHEDIR:-{images}/cache}}' in job
    assert f'export APPTAINER_CACHEDIR=${{APPTAINER_CACHEDIR:-{images}/cache}}' in job
    if isinstance(runner, Nextflow):
        assert f'export NXF_SINGULARITY_CACHEDIR={images}/nextflow' in job and 'CWL_SINGULARITY' not in job
        assert files['nextflow_site/nextflow.config'].startswith('singularity { enabled = false; autoMounts = true }')
    else:
        assert f'export CWL_SINGULARITY_CACHE={images}' in job and ' --singularity ' in job
    assert json.loads(files['run.json'])['outdir'] == [str(site / 'results'), 'RunConfig(...)']
    assert files['crlf.txt'] == 'a\rb\r\n'


_LEFT = {
    Toil.name: [
        'exit',
        'job.sh',
        'leader',
        'out',
        'provenance',
        'run.json',
        'run.log',
        'site.cwl',
        'site_inputs.yml',
        'stdout',
        'toil',
    ],
    Cwltool.name: [
        'exit',
        'job.sh',
        'leader',
        'out',
        'output_site.json',
        'provenance',
        'run.json',
        'run.log',
        'site.cwl',
        'site_inputs.yml',
        'stdout',
    ],
    Nextflow.name: ['exit', 'job.sh', 'leader', 'made', 'nextflow_site', 'out', 'run.json', 'run.log', 'stdout'],
    f'{Toil.name} on Slurm': [
        'batch',
        'exit',
        'job.sh',
        'leader',
        'out',
        'run.json',
        'run.log',
        'site.cwl',
        'site_inputs.yml',
        'stdout',
        'toil',
    ],
}
_TOIL = Toil('--maxJobs=3', '--clean', 'onSuccess', '--targetTime', '1')
_EACH = [
    pytest.param(
        kind,
        runner,
        settings,
        id=f'{kind.__name__}-{runner.name}',
        marks=[pytest.mark.nextflow] if isinstance(runner, Nextflow) else [],
    )
    for kind, runner, settings in [
        *(
            (sites.Machine, runner, SlurmSettings())
            for runner in (_TOIL, Cwltool('--timestamps'), Nextflow('-qs', '3', '-resume'))
        ),
        (sites.Slurm, _TOIL, SlurmSettings()),
        (sites.Slurm, Cwltool('--timestamps'), SlurmSettings(steps_partition='no where', steps_time='never')),
        (sites.Slurm, Nextflow('-qs', '3', '-resume'), SlurmSettings()),
    ]
]


@pytest.mark.parametrize(('kind', 'runner', 'settings'), _EACH)
def test_each_runner_returns_on_each_site_what_it_returns_in_a_local_run(
    site: Path,
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    kind: _Kind,
    runner: Runner,
    settings: SlurmSettings,
) -> None:
    """`Machine` and `Slurm` runs across `Toil`, `Cwltool`, and `Nextflow` match `workflow.run` outputs."""
    on_slurm = kind is sites.Slurm and bool(request.getfixturevalue('slurm'))
    (workflow, inputs), there, toil = _filled(), site / 'results' / 'site', isinstance(runner, Toil)
    target = 'nextflow' if isinstance(runner, Nextflow) else 'cwl'
    config = RunConfig('results/site').relative_to(str(site)).log_level('DEBUG').slurm_settings(settings)
    machine = _at(kind, site, runs=str(site / _RUNS))
    run = machine.submit(workflow, config, inputs=inputs, target=target, runner=runner)
    parallel = '' if isinstance(runner, Cwltool) else f', at most 3 at once ({runner.flags[0].partition("=")[0]})'
    printed = capsys.readouterr()
    assert [line for line in printed.out.splitlines() if not line.startswith('Slurm')][:3] == [
        f'Submitting {run.id} to localhost: {shlex.join([runner.name, *runner.flags])} (runner=){parallel}.',
        f'Outputs: {there} (RunConfig(...))',
        f'From anywhere, {run!r} follows it.',
    ]
    assert printed.err.count('[E403]') == (2 if toil or (on_slurm and target == 'nextflow') else 0)
    status, folder = run.wait(timeout=600), site / _RUNS / run.id
    assert status.state is RunState.COMPLETED and status.outputs is not None, run.logs()
    assert run.logs() == (folder / 'run.log').read_text(encoding='utf-8')
    assert status.started_at is not None and status.ended_at is not None and status.started_at <= status.ended_at
    local_res = workflow.run(
        inputs=inputs,
        config=RunConfig('results/here').relative_to(str(site)),
        runner=runner,
        target=target,
        basepath=str(site / 'here'),
    )
    assert local_res is not None and local_res.outputs is not None
    outcomes = [
        {
            name: (
                observed(value),
                str(Path(value.get('path') or unquote(urlsplit(value['location']).path)).relative_to(outdir)),
            )
            for name, value in outputs.items()
        }
        for outputs, outdir in ((status.outputs, there), (local_res.outputs, local_res.outdir))
    ]
    assert outcomes[0] == outcomes[1] and {name: where for name, (_, where) in outcomes[0].items()} == {
        'out': 'out.txt',
        'masks': 'masks',
    }
    assert repr(run) == f'{machine!r}.attach({run.id!r})' and machine.attach(run.id).status() == status
    assert sorted(os.listdir(folder)) == sorted(_LEFT[f'{runner.name} on Slurm' if on_slurm and toil else runner.name])
    line = shlex.split((folder / 'job.sh').read_text(encoding='utf-8').splitlines()[-1])
    if toil:
        assert line[line.index('--maxJobs') + 1] == '3' and line[line.index('--logLevel') + 1] == 'DEBUG'
        assert line.index('--logLevel') < line.index('--targetTime')
    if isinstance(runner, Nextflow):
        assert re.findall(
            r"executor '(\w+)' > .*?capacity[:=] ?(\d+);",
            (folder / 'nextflow_site' / '.nextflow.log').read_text(encoding='utf-8'),
        ) == [('slurm' if on_slurm else 'local', '3')]
        assert (folder / 'made' / 'masks').is_dir()


_Ended = tuple[RunState, str, int | None]
_ENDS: list[tuple[str, str | None, _Ended]] = [
    ('cancel', None, (RunState.CANCELLED, 'cancelled', 143)),
    ('cancel', 'cancelled', (RunState.CANCELLED, 'cancelled', None)),
    ('age', 'none', (RunState.FAILED, 'never claimed', None)),
    ('kill', None, (RunState.FAILED, 'killed', None)),
]


@pytest.mark.parametrize(('end', 'held', 'ended'), _ENDS)
def test_a_run_that_fails_is_cancelled_killed_or_never_starts_ends_with_no_outputs(
    site: Path,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
    held: str | None,
    ended: _Ended,
) -> None:
    """Cancelled, aged, or `SIGKILL`ed runs empty `outdir` and release it for subsequent submissions."""
    held_job = '[ -n "${BASH_EXECUTION_STRING-}" ] || sleep 3\n' if held else ''
    (site / '.bash_profile').write_text(f'PATH={_gnu_stat(site)}:$PATH\n{held_job}', encoding='utf-8')
    monkeypatch.setenv('HOME', str(site))
    outdir, config = site / 'results' / 'p1', RunConfig('results/p1').relative_to(str(site))
    workflow, inputs = _wf_step('step', 'sh', '-c', 'touch "$0/partial"; sleep 600', str(outdir))
    run = _machine(site).submit(workflow, config, inputs=inputs)
    folder = site / 'runs' / run.id

    def errors() -> list[Any]:
        return [d for d in _machine(site).check(workflow, config, inputs=inputs) if d.severity is Severity.ERROR]

    while not held and not (outdir / 'partial').exists():
        time.sleep(0.5)
    assert end != 'cancel' or (run.cancel() and run.cancel())
    if end == 'age':
        os.utime(folder / 'run.json', (time.time() - 60 * _states.UNCLAIMED_MINUTES - 60,) * 2)
        folder.chmod(0o555)
        assert run.status().state is RunState.QUEUED
        folder.chmod(0o755)
    if end == 'kill':
        os.killpg(int(os.readlink(folder / 'leader')), signal.SIGKILL)
        assert any(f'used by run {run.id}' in d.message for d in errors())
    status = run.wait(timeout=300)
    assert (status.state, status.exit_code, status.steps) == (ended[0], ended[2], ())
    assert ended[1] in str(status.reason) and os.listdir(outdir) == [] and errors() == []
    if end == 'kill':
        next_wf, next_in = _wf_step('step', 'sh', '-c', 'echo b > "$0/b.txt"', str(outdir))
        after = _machine(site).submit(next_wf, config, inputs=next_in, runner=Cwltool())
        assert after.wait(timeout=300).state is RunState.COMPLETED, after.logs()
        killed = _machine(site).attach(run.id)
        assert (killed.status().state, killed.status().reason) == (status.state, status.reason)
        killed._act(Decision(RunState.FAILED, 'x', empty=True))
        assert sorted(os.listdir(outdir)) == ['b.txt', 'out.txt']
    time.sleep(4 if held else 0)
    assert not held or (
        os.readlink(folder / 'leader') == held
        and not any((folder / name).exists() for name in ('exit', 'toil', 'stdout'))
    )


@pytest.mark.parametrize('lost', ['before', 'after', 'ended', 'claimed', 'refused', 'squeue', 'sacct'])
def test_a_submit_whose_answer_is_lost_adopts_the_job_slurm_took_or_submits_it_again(
    site: Path,
    slurm: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lost: str,
) -> None:
    """When `sbatch`'s reply is lost, `Slurm.submit` adopts the queued/accounted job or resubmits idempotently."""
    asked = 'sacct() { case "$*" in *--name=*) echo "sacct: gone" >&2; return 1 ;; esac; command sacct "$@"; }; '
    (site / '.bash_profile').write_text(
        'if [ -n "${BASH_EXECUTION_STRING-}" ]; then sbatch() { [ "$1" != --parsable ] || { kill -HUP $$; '
        'kill -PIPE $$; }; command sbatch "$@"; }; ' + (asked if lost == 'sacct' else '') + 'fi\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('HOME', str(site))
    (slurm / 'lose').write_text(
        {'refused': '', 'squeue': 'before', 'sacct': 'before', 'claimed': 'before ended'}.get(lost, lost),
        encoding='utf-8',
    )
    (slurm / 'broken').write_text({'refused': 'sbatch', 'squeue': 'squeue'}.get(lost, ''), encoding='utf-8')
    if lost in ('before', 'after'):
        (slurm / 'hold').touch()
    config = RunConfig('results').relative_to(str(site))
    wf, inputs = _COPY()
    if lost in ('refused', 'squeue', 'sacct'):
        with pytest.raises(SophiosError) as caught:
            _slurm_site(site).submit(wf, config, inputs=inputs)
        run_id = capsys.readouterr().out.split()[1]
        messages = [d.message for d in caught.value.diagnostics]
        assert {d.code for d in caught.value.diagnostics} == {Code.E503} and not fake_slurm.jobs(slurm)
        if lost == 'refused':
            assert len(messages) == 2 and 'did not start' in messages[1]
            assert os.readlink(site / 'runs' / run_id / 'leader') == 'none'
            assert 'Slurm refused its job' in str(_slurm_site(site).attach(run_id).status().reason)
        else:
            assert len(messages) == 3 and lost in messages[1] and messages[2].startswith(
                f'run {run_id} may have started')
        return
    run = _slurm_site(site).submit(wf, config, inputs=inputs)
    folder = site / 'runs' / run.id
    printed = capsys.readouterr().out.splitlines()
    assert printed[1].startswith('Slurm: partition normal (') and printed[3] == 'Slurm has it as job 4242.'
    again = (
        subprocess.run(['sbatch', '--parsable', str(folder / 'job.sh')],
                       capture_output=True, text=True, check=True).stdout.strip()
        if lost in ('before', 'after')
        else None
    )
    (slurm / 'hold').unlink(missing_ok=True)
    assert run.wait(timeout=300).state is RunState.COMPLETED, run.logs()
    first, *later = [job for job in _settled(slurm) if job['name'] == run.id]
    assert (first['id'], [(job['id'], job['state'], job['start'] >= first['end']) for job in later]) == (
        '4242',
        [(again, 'COMPLETED', True)] if again else [],
    )
    assert (os.readlink(folder / 'leader'), (folder / 'exit').read_text()) == (first['id'], '0\n')
