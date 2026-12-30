"""The parts of `sophios.sites` that need no site: its states, its URL, how it quotes and reads values, the scripts it
writes, run by a local `bash`, where Slurm places a run, and what it refuses before anything is sent."""
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
import copy
import dataclasses
from functools import partial
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from typing import Any, Final

from hypothesis import example, given, strategies as st
import pytest
from sophios.surface import syntax

from sophios import runners, sites
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, types
from sophios.diagnostics import Code, SophiosError
from sophios.doors.cwl import CwlImporter
from sophios.kernel import abt
from sophios.runners import Cwltool, Nextflow, RunConfig, Runner, RunPolicy, RunSettings, SlurmSettings, Toil
from sophios.runtime._bundle import workflow_resource_summary
from sophios.runtime.backends import RunRequest
from sophios.runtime.status import RunState
from sophios.sites import _runners, _site, _slurm, _ssh
from sophios.sites._states import ENDED_GRACE, UNCLAIMED_MINUTES, Decision, Folder, Job, decide, read_jobs

from .. import fake_slurm
from ..budgets import budget
from ..helpers import load_core_tool

_WINDOWS: Final = "a site's paths are POSIX, so Sophios makes none on Windows itself"
#: Spaces, both quotes, a command substitution and a newline: a name a shell reads as many words, or runs.
_HOSTILE = 'a b\'c"d$(touch PWNED)e\nf'
#: The same without the newline, a control character that an outputs folder may not hold.
_HOSTILE_FOLDER = _HOSTILE.replace('\n', '')

_GROOVY_LITERAL = re.compile(r"'(?:\\.|[^'\\])*'")
_GROOVY_ESCAPES = {'\\\\': '\\', "\\'": "'", '\\n': '\n', '\\r': '\r', '\\t': '\t'}


def _groovy_unescape(body: str) -> str:
    return re.sub(r'\\.', lambda match: _GROOVY_ESCAPES[match[0]], body)


@contextmanager
def _local(home: Path | None = None) -> Iterator[None]:
    """`ssh [user@]host` as a local `bash -c`; with `home`, a login profile of the test's own."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_ssh, '_transport', lambda url: ['bash', '-c'])
        if home is not None:
            patch.setenv('HOME', str(home))
        yield


def _step(
    name: str,
    which: str,
    *,
    source: str | None = None,
    kind: str = 'File',
) -> Workflow:
    """Build a 1-step workflow around `tests/core/data/tools/<which>.cwl`."""
    built = load_core_tool(which)
    if source is not None:
        port_t = types.File if kind == 'File' else types.Dir
        wf_in = Inputs(**{f'{name}_source': port_t})
        step = Step(name, built).bind(source=getattr(wf_in, f'{name}_source'))
    else:
        wf_in = Inputs()
        step = Step(name, built)
    return Workflow('site', inputs=wf_in, steps=[step], outputs=Outputs(out=step.out))


@pytest.fixture(name='slurm')
def _fake_slurm(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The fake Slurm's state folder, its commands first on PATH; every job it still has is cancelled after."""
    folder = tmp_path_factory.mktemp('slurm')
    for name, value in fake_slurm.install(folder).items():
        monkeypatch.setenv(name, value)
    yield folder / 'state'
    for job in fake_slurm.jobs(folder / 'state'):
        (folder / 'state' / f'cancel-{job["id"]}').touch()


_QUEUED = RunState.QUEUED
_RUNNING = RunState.RUNNING
_FAILED = RunState.FAILED


def _failing() -> Sequence[Job]:
    raise SophiosError.error(Code.E503, 'squeue exited with status 1')


_UNCLAIMED_SECS: Final = 60 * UNCLAIMED_MINUTES
_BAD_PENDING: Final = frozenset({'PartitionTimeLimit', 'BadConstraints'})
_TERMINAL_SLURM: Final = ('COMPLETED', 'FAILED', 'CANCELLED by 1000', 'TIMEOUT', 'OUT_OF_MEMORY', 'NODE_FAIL')


@st.composite
def _st_decide_input(draw: st.DrawFn) -> tuple[bool, Folder, str | None, tuple[Job, ...]]:
    """Generate stratified machine/Slurm snapshots across all 4 lifecycle regimes and exact grace/exit boundaries."""
    scratch = draw(st.sampled_from((None, '/r/toil')))
    regime = draw(st.sampled_from(('terminal_folder', 'unclaimed', 'machine_claimed', 'slurm_claimed')))
    if regime == 'terminal_folder':
        on_slurm = draw(st.booleans())
        leader = draw(st.sampled_from(('cancelled', 'none', '7' if on_slurm else '4242')))
        reasons = (None, 'stopped', 'cancelled; cut short') if leader in ('cancelled', 'none') else (
            'stopped', 'cancelled; cut short',
        )
        reason = draw(st.sampled_from(reasons))
        return on_slurm, Folder(leader, False, None, reason=reason), scratch, ()
    if regime == 'unclaimed':
        on_slurm = draw(st.booleans())
        age = draw(st.sampled_from((0, _UNCLAIMED_SECS - 1, _UNCLAIMED_SECS, _UNCLAIMED_SECS + 1)))
        jobs: list[Job] = []
        if on_slurm:
            kind = draw(st.sampled_from(('absent', 'pending_ok', 'pending_bad', 'running', 'ended')))
            if kind == 'pending_ok':
                jobs.append(Job('7', True, 'PENDING', 'Priority'))
            elif kind == 'pending_bad':
                jobs.append(Job('7', True, 'PENDING', 'PartitionTimeLimit'))
            elif kind == 'running':
                jobs.append(Job('7', True, 'RUNNING'))
            elif kind == 'ended':
                jobs.append(Job('7', True, draw(st.sampled_from(_TERMINAL_SLURM)),
                                ended=draw(st.sampled_from((0, ENDED_GRACE - 1, ENDED_GRACE)))))
        return on_slurm, Folder('', False, None, age=age), scratch, tuple(jobs)
    if regime == 'machine_claimed':
        alive = draw(st.booleans())
        exit_code = draw(st.sampled_from((None, 0, 1, 128, 129, 137, 143, 255)))
        return False, Folder('4242', alive, exit_code), scratch, ()
    # regime == 'slurm_claimed'
    exit_code = draw(st.sampled_from((None, 0, 1, 128, 129, 137, 143)))
    jobs = []
    leader_kind = draw(st.sampled_from(('absent', 'running', 'ended')))
    if leader_kind == 'running':
        jobs.append(Job('7', True, 'RUNNING'))
    elif leader_kind == 'ended':
        jobs.append(Job('7', True, draw(st.sampled_from(_TERMINAL_SLURM)),
                        ended=draw(st.sampled_from((0, ENDED_GRACE - 1, ENDED_GRACE)))))
    step_kind = draw(st.sampled_from(('none', 'running', 'pending', 'bad_pending', 'ended')))
    if step_kind == 'running':
        jobs.append(Job('8', False, 'RUNNING'))
    elif step_kind == 'pending':
        jobs.append(Job('8', False, 'PENDING', 'Priority'))
    elif step_kind == 'bad_pending':
        jobs.append(Job('8', False, 'PENDING', 'BadConstraints'))
    elif step_kind == 'ended':
        jobs.append(Job('8', False, 'COMPLETED', ended=0))
    return True, Folder('7', False, exit_code), scratch, tuple(jobs)


def _assert_decide_laws(on_slurm: bool, folder: Folder, scratch: str | None, jobs: tuple[Job, ...]) -> Decision:
    """Assert the full folder-first, Slurm grace/cancel, claim_none, and signal-exit specification of `decide`."""
    queue = partial(tuple, jobs) if on_slurm else None
    failing = _failing if on_slurm else None
    decision = decide(folder, scratch, queue)
    folder_decides = (
        not on_slurm or folder.reason is not None or folder.leader in ('cancelled', 'none')
        or folder.exit in range(129)
    )
    if folder_decides:
        assert decide(folder, scratch, failing) == decision
    else:
        with pytest.raises(SophiosError):
            decide(folder, scratch, failing)
    if decision.state in (_QUEUED, _RUNNING):
        assert not (decision.empty or decision.stop or decision.claim_none or decision.cancel)
    if folder.reason is not None:
        exp = RunState.CANCELLED if folder.reason.startswith('cancelled') else _FAILED
        assert decision == Decision(exp, folder.reason)
        return decision
    assert (f'rm -rf {scratch}' in str(decision.reason)) is (scratch is not None and decision.empty)
    if folder.exit == 0:
        assert decision == Decision(RunState.COMPLETED)
    elif folder.leader == 'cancelled':
        assert decision.state is RunState.CANCELLED and not decision.cancel
    elif folder.leader == 'none':
        assert decision.state is _FAILED and not decision.claim_none
    elif folder.exit is not None and folder.exit <= 128:
        assert decision.state is _FAILED and not decision.cancel
    elif not on_slurm:
        if folder.exit == 143:
            assert decision.state is RunState.CANCELLED
        elif folder.exit is not None:
            assert decision.state is _FAILED and not decision.empty
        elif not folder.leader:
            if folder.age < _UNCLAIMED_SECS:
                assert decision.state is _QUEUED and not decision.claim_none
            else:
                assert decision.state is _FAILED and decision.claim_none
        elif folder.alive:
            assert decision.state is _RUNNING
        else:
            assert decision.state is _FAILED and decision.empty
    else:
        never = any(j.state == 'PENDING' and j.pending in _BAD_PENDING and folder.exit is None for j in jobs)
        if not folder.leader:
            live_leader = any(j.leader and (j.ended is None or j.ended < ENDED_GRACE) for j in jobs)
            if never:
                assert decision.state is _FAILED and decision.stop
            elif live_leader or folder.age < _UNCLAIMED_SECS:
                assert decision.state is _QUEUED and not decision.claim_none
            else:
                assert decision.state is _FAILED and decision.claim_none
        else:
            leader = next((j for j in jobs if j.id == folder.leader), None)
            running = (
                folder.exit is None if leader is None
                else (leader.ended is None or (folder.exit is None and leader.ended < ENDED_GRACE))
            )
            if running:
                assert (decision.state is _FAILED and decision.stop) if never else (decision.state is _RUNNING)
            else:
                left = tuple(j.id for j in jobs if not j.leader and j.ended is None)
                assert decision.cancel == left and decision.empty is (folder.exit is None)
                is_cancel = leader is not None and leader.state.startswith('CANCELLED') and folder.exit in (143, None)
                assert decision.state is (RunState.CANCELLED if is_cancel else _FAILED)
    return decision


@pytest.mark.fast
@budget(200)
@given(case=_st_decide_input(), dt=st.sampled_from((0, 1, ENDED_GRACE, _UNCLAIMED_SECS)))
def test_a_runs_state_is_its_folders_then_its_schedulers_and_an_end_never_changes(
    case: tuple[bool, Folder, str | None, tuple[Job, ...]], dt: int,
) -> None:
    """Over machine and Slurm snapshots, `decide` obeys folder precedence, grace/cancel, claim_none, and finality."""
    on_slurm, folder, scratch, jobs = case
    decision = _assert_decide_laws(on_slurm, folder, scratch, jobs)
    if decision.state in (_QUEUED, _RUNNING):
        return
    next_folder = dataclasses.replace(
        folder,
        leader='none' if decision.claim_none else folder.leader,
        reason=decision.reason if (decision.empty or decision.stop) else folder.reason,
        age=folder.age + dt,
    )
    next_jobs = tuple(
        dataclasses.replace(j, ended=j.ended + dt) if j.ended is not None else j
        for j in jobs if j.id not in decision.cancel
    )
    after = decide(next_folder, scratch, partial(tuple, next_jobs) if on_slurm else None)
    assert (after.state, after.reason, after.claim_none, after.empty, after.stop, after.cancel) == (
        decision.state, decision.reason, False, False, False, (),
    )


_PENDING: dict[str, tuple[str, str] | None] = {
    'PartitionTimeLimit': ('(time=', '(steps_time='),
    'QOSMaxWallDurationPerJobLimit': ('(time=', '(steps_time='),
    'InvalidAccount': ('SBATCH_ACCOUNT', 'SBATCH_ACCOUNT'),
    'InvalidQOS': ('SBATCH_QOS', 'SBATCH_QOS'),
    'QOSMaxMemoryPerNode': ('(memory=', "tool's resources"),
    'BadConstraints': ('(memory=', "tool's resources"),
    'Priority': None,
    'AssocGrpCpuLimit': None,
}
_QUEUE_CASES: list[tuple[Folder, str, str, RunState, str | None]] = [
    (Folder('', False, None), 'squeue: warning: x|y\n7|PENDING|Priority|sophios:r|r', '', _QUEUED, 'Priority'),
    (Folder('7', False, None), '9|PENDING|PartitionTimeLimit|sophios:other|o', 'sacct: x|y\n7|RUNNING|Unknown', _RUNNING, None),
    (Folder('7', False, 143), '', '7|TIMEOUT|1000', _FAILED, 'time limit'),
    *(
        (Folder('7', False, None), '', f'7|{end}|1000', _FAILED, f'job {end}: ')
        for end in ('OUT_OF_MEMORY', 'PREEMPTED', 'NODE_FAIL')
    ),
    (Folder('7', False, None), '9|PENDING|Dependency|sophios:r|r', '7|FAILED|1000', _FAILED, '(Slurm: FAILED)'),
    (Folder('7', False, 137), '', '', _FAILED, 'no longer lists its job'),
    (Folder('7', False, None), '', '7|CANCELLED by 1000|1000', RunState.CANCELLED, 'cut short'),
    *(
        (Folder('', False, None), f'7|PENDING|{w}|sophios:r|r', '', _FAILED if t else _QUEUED, t[0] if t else w)
        for w, t in _PENDING.items()
    ),
    *(
        (
            Folder('7', False, None),
            f'7|RUNNING|None|sophios:r|r\n9|PENDING|{w}|sophios:r|toil|9',
            '',
            _FAILED if t else _RUNNING,
            t[1] if t else None,
        )
        for w, t in _PENDING.items()
    ),
]


@pytest.mark.fast
@pytest.mark.parametrize(('folder', 'listed', 'accounted', 'state', 'word'), _QUEUE_CASES)
def test_a_run_on_slurm_reads_as_its_folder_and_its_own_jobs_say(
    folder: Folder,
    listed: str,
    accounted: str,
    state: RunState,
    word: str | None,
) -> None:
    """`read_jobs` filters `squeue`/`sacct` rows to this run's comment/leader and points at the setting to change."""
    decision = decide(folder, '/r/toil', partial(read_jobs, 'r', listed, accounted, 1000 + 2 * 60))
    assert decision.state is state and (decision.reason is None if word is None else word in str(decision.reason))


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@budget(20)
@given(st.lists(st.text(st.characters(exclude_categories=['Cs'], exclude_characters='\x00')), max_size=4))
def test_every_value_a_script_carries_reaches_bash_as_it_was(
    tmp_path_factory: pytest.TempPathFactory,
    values: list[str],
) -> None:
    """Every value enters a script quoted by `_q`, through the sha256 guard on ssh's stdin."""
    with _local(tmp_path_factory.getbasetemp()):
        output = _ssh._call('ssh://localhost', 'printf "%s\\0" start ' + ' '.join(map(_ssh._q, values)))
    assert output == b''.join(f'{value}\0'.encode() for value in ['start', *values])


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize(
    ('profile', 'code', 'token'),
    [
        ('', Code.E503, 'has no run'),
        ('echo Welcome to the cluster', Code.E503, 'has no run'),
        ('read -r eaten', Code.E503, 'arrive whole'),
    ],
)
def test_a_script_runs_there_only_as_it_was_sent(
    tmp_path: Path,
    profile: str,
    code: Code,
    token: str,
) -> None:
    """Login-profile output is ignored; a profile reading stdin trips the sha256 guard (`E503`)."""
    (tmp_path / '.bash_profile').write_text(profile + '\n', encoding='utf-8')
    with _local(tmp_path), pytest.raises(SophiosError) as caught:
        sites.Machine('ssh://localhost', runs=str(tmp_path)).attach('-site-20261109T000000-00000000')
    (diag,) = caught.value.diagnostics
    assert diag.code is code and token in diag.message


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
def test_a_strict_login_profile_does_not_reach_the_script(tmp_path: Path) -> None:
    """A profile's `set -eo pipefail` is reset, so a failing command is answered and the script goes on."""
    (tmp_path / '.bash_profile').write_text('set -eo pipefail\n', encoding='utf-8')
    with _local(tmp_path):
        reply = _ssh._Said(_ssh._call('ssh://localhost', '\n'.join([_ssh._ANSWER, 'answer false', 'echo on'])))
    assert reply.answer() == (1, '') and reply.line() == 'on'


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize(
    ('url', 'ssh'),
    [
        ('ssh://my-ec2', ['my-ec2']),
        ('ssh://me@cluster.example.org', ['me@cluster.example.org']),
        ('ssh://me@10.0.0.7:2222', ['-p', '2222', 'me@10.0.0.7']),
        ('ssh://_h:65535', ['-p', '65535', '_h']),
        *(
            (url, None)
            for url in (
                'my-ec2',
                'me@my-ec2',
                'ssh://',
                'ssh://h/',
                'ssh://h/runs',
                'ssh://h?x=1',
                'ssh://h#x',
                'ssh://-oProxyCommand=sh',
                'ssh://-v',
                'ssh://-l@h',
                'ssh://me:secret@h',
                'ssh://h:0',
                'ssh://h:x',
                'ssh://h:65536',
                'ssh://h:123456',
                'ssh://h b',
                'sftp://h',
                'SSH://h',
                'ssh://[::1]',
                7,
            )
        ),
    ],
)
def test_a_site_is_named_by_an_ssh_url_and_ssh_is_given_its_user_host_and_port(
    url: Any,
    ssh: list[str] | None,
) -> None:
    """`ssh://[user@]host[:port]` and nothing else; `_unreachable` formats `E503` naming the host."""
    if ssh is None:
        with pytest.raises(ValueError, match='ssh://'):
            sites.Machine(url, runs='/r')
        return
    assert _ssh._transport(sites.Machine(url, runs='/r').url) == [
        'ssh',
        '-T',
        '-o',
        'BatchMode=yes',
        '-o',
        'RemoteCommand=none',
        '-o',
        'ConnectTimeout=20',
        '-o',
        'ServerAliveInterval=15',
        '-o',
        'ServerAliveCountMax=3',
        *ssh,
    ]
    err = _ssh._unreachable(url, 'why')
    assert err.diagnostic.code is Code.E503 and f'{ssh[-1].rpartition("@")[2]} cannot' in str(err)


_CHECKED: list[tuple[dict[str, Any], str]] = [
    ({'config': RunConfig(7)}, 'folder 7 is not'),  # type: ignore[arg-type]
    ({'config': RunConfig('o').relative_to(7)}, 'relative_to 7'),  # type: ignore[arg-type]
    ({'config': RunConfig('')}, 'is empty'),
    ({'target': 'bash'}, 'unknown target'),
    ({'runner': Nextflow()}, 'No backend runs cwl'),
    ({'runner': 'toil-cwl-runner'}, 'runner= takes a value'),
    ({'runner': Toil(container_engine='podman')}, 'the engine is'),
    ({'runner': Nextflow(container_engine='singularity'), 'target': 'nextflow'}, 'the engine is'),
    *(
        ({'runner': runner}, 'pulls')
        for runner in (
            Cwltool(pull_dir='/p'),
            Toil(provenance=False),
            Cwltool(cache_dir='c'),
            Cwltool(remove_entrypoints=True),
            Cwltool(ignore_install=True),
            Cwltool(ignore_processes=True),
        )
    ),
    ({'runner': Toil('--maxJobs', '0')}, "--maxJobs '0'"),
    ({'runner': Toil('--maxJobs=')}, "--maxJobs ''"),
    ({'runner': Nextflow('-qs', 'x'), 'target': 'nextflow'}, "-qs 'x'"),
    ({'runner': Nextflow('-queue-size', '0'), 'target': 'nextflow'}, "-queue-size '0'"),
    ({'runner': Toil('--maxJobs')}, '--maxJobs needs a value'),
    ({'runner': Toil('--clean', 'some')}, 'Toil takes'),
    ({'runner': Toil('--maxJobs', 8)}, 'each flag is a string'),  # type: ignore[arg-type]
    ({'runner': Nextflow('-w=/x'), 'target': 'nextflow'}, 'sets -work-dir'),
    ({'runner': Toil('--singularity')}, 'sets --singularity'),
    ({'run_id': '../x'}, 'run id'),
    ({'run_id': 7}, 'run id'),
]
_REFUSED: list[tuple[type[sites.Machine | sites.Slurm], dict[str, Any], dict[str, Any] | None, str]] = [
    *(
        (sites.Machine, {name: value}, None, f'{name}={value!r}')
        for name in ('runs', 'bin')
        for value in (
            'r',
            '/r b',
            '/r\tb',
            "/r'b",
            '/r"b',
            '/r$(touch x)',
            '/r`x`',
            '/r\nb',
            '/r:b',
            '/r#b',
            '/r%j',
            '/r\\b',
            '/r\u00e9',
        )
    ),
    (sites.Machine, {'container_engine': 7}, None, 'container_engine='),
    *(
        (kind, {'bin': None}, {}, f'as {kind.__name__}(url, runs=..., bin=...)')
        for kind in (sites.Machine, sites.Slurm)
    ),
    (sites.Slurm, {}, {'config': RunConfig().slurm_settings(SlurmSettings(time='0'))}, "SlurmSettings(time=...): '0'"),
    (
        sites.Slurm,
        {},
        {'config': RunConfig().slurm_settings(SlurmSettings(steps_time='0-0', memory='8GB'))},
        "8G\nSlurmSettings(steps_time=...): '0-0'",
    ),
    (
        sites.Slurm,
        {},
        {
            'config': RunConfig().slurm_settings(SlurmSettings(steps_time='0')),
            'target': 'nextflow',
            'runner': Nextflow(),
        },
        "SlurmSettings(steps_time=...): '0'",
    ),
    *((sites.Machine, {}, options, token) for options, token in _CHECKED),
]


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize(('kind', 'settings', 'options', 'token'), _REFUSED)
def test_no_setting_is_taken_that_a_site_cannot_read(
    kind: type[sites.Machine | sites.Slurm],
    settings: dict[str, Any],
    options: dict[str, Any] | None,
    token: str,
) -> None:
    """Invalid site or runner options raise `ValueError` locally before any SSH call."""
    with _local(), pytest.raises(ValueError, match=re.escape(token)):
        machine = kind('ssh://h', **{'runs': '/r', 'bin': '/b', 'container_engine': 'singularity', **settings})
        if options is not None and 'run_id' in options:
            machine.attach(options['run_id'])
        elif options is not None:
            machine.check(_step('s', 'ok'), **options)


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize(
    ('runner', 'engine', 'passed', 'parsed'),
    [
        (Toil(), 'docker', (), {'max_parallel': ('64', "Sophios's default"), 'clean': ('always', "Sophios's default")}),
        (
            Toil('--logLevel', 'DEBUG', '--maxJobs=8', '--clean', 'never', '--maxJobs', '9', '--targetTime', '1'),
            'docker',
            ('--logLevel', 'DEBUG', '--targetTime', '1'),
            {'max_parallel': ('9', '--maxJobs'), 'clean': ('never', '--clean')},
        ),
        (
            Toil('--clean=onError', '--singularity'),
            'docker',
            ('--singularity',),
            {'max_parallel': ('64', "Sophios's default"), 'clean': ('onError', '--clean')},
        ),
        (Nextflow('-qs=3', '-resume', '-name', 'x'), 'singularity',
         ('-resume', '-name', 'x'), {'max_parallel': ('3', '-qs')}),
        (Nextflow('-qs', '3', '-queue-size', '5'), 'docker', (), {'max_parallel': ('5', '-queue-size')}),
        (Cwltool('--parallel', '--disable-pull', '--quiet', quiet=False),
         'docker', ('--parallel', '--disable-pull', '--quiet'), {}),
        (Cwltool(quiet=True), 'podman', (), {}),
        (Cwltool(keep_going=True), 'docker', (), {}),
        (
            Toil(keep_going=True),
            'docker',
            (),
            {'max_parallel': ('64', "Sophios's default"), 'clean': ('always', "Sophios's default")},
        ),
        (Nextflow(keep_going=True), 'docker', (), {'max_parallel': ('64', "Sophios's default")}),
    ],
)
def test_a_runner_values_flags_are_read_by_the_site_or_passed_on_in_order(
    runner: Runner,
    engine: str,
    passed: tuple[str, ...],
    parsed: dict[str, tuple[str, str]],
) -> None:
    """Toil `--maxJobs`/`--clean` and Nextflow `-qs` are extracted; remaining flags pass through in order."""
    machine = sites.Machine('ssh://h', runs='/r', bin='/b', container_engine=engine)
    assert machine._read(runner) == (passed, parsed)
    assert machine._engined(runner).keep_going is runner.keep_going
    values = {k: v for k, (v, _) in parsed.items()}
    if runner.keep_going and runner.name in (Cwltool.name, Toil.name):
        there = machine._there(runner, '/run', values)
        script = machine._job(RunRequest('wf', Path('/run'), RunSettings(there, '/run/out')), values, ())
        expected_flag = '--on-error continue' if runner.name == Cwltool.name else '--stopOnFirstFailure false'
        assert expected_flag in script
    elif runner.keep_going and runner.name == Nextflow.name:
        with pytest.raises(SophiosError) as exc:
            machine.check(
                Workflow('stub'),
                config=RunConfig('/out').policy(RunPolicy(after_failure='stop')),
                target='nextflow',
                runner=runner,
            )
        assert exc.value.diagnostic.code is Code.E403


_NAMES = st.from_regex(r'[A-Za-z0-9_.-]{1,7}', fullmatch=True)
_TIMES = st.builds(
    lambda days, parts: f'{days}-' * (days is not None) + ':'.join(map(str, parts)),
    st.none() | st.integers(0, 3),
    st.lists(st.integers(0, 70), min_size=1, max_size=3),
).filter(lambda time_s: bool(set(time_s) - set('0:-')))
_PLACEMENT = st.fixed_dictionaries(
    {'steps_partition': _NAMES, 'steps_time': _TIMES, 'partition': _NAMES, 'time': _TIMES},
    optional={
        'gpu_partition': _NAMES,
        'account': st.from_regex(_slurm._ACCOUNT, fullmatch=True),
        'memory': st.sampled_from(['8G', '512M']),
        'cpus': st.integers(1, 64).map(str),
        'gpus': st.integers(1, 8).map(str),
    },
)


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@budget(25)
@given(
    st.integers(1, 1000),
    st.sampled_from(['always', 'onError', 'onSuccess', 'never']),
    st.sampled_from(['docker', 'podman', 'singularity']),
    st.sampled_from(['out', 'results/p1']),
    st.none() | _PLACEMENT,
)
def test_toils_command_line_reads_back_as_the_site_set_it_and_nextflows_block_asks_the_same(
    tmp_path_factory: pytest.TempPathFactory,
    max_parallel: int,
    clean: str,
    engine: str,
    outdir: str,
    placement: dict[str, str] | None,
) -> None:
    """Toil's `job.sh` line parses cleanly via Toil's own `get_options`, and Nextflow's config block matches it."""
    from toil.cwl.cwltoil import get_options

    run = str(tmp_path_factory.mktemp('runs') / 'wf-1')
    site = (sites.Machine if placement is None else sites.Slurm)(
        'ssh://h', runs='/r', bin='/opt/run/bin', container_engine=engine
    )
    settings = {'max_parallel': str(max_parallel), 'clean': clean, **(placement or {})}
    runner = Toil(*site._RUNNERS[Toil.name](run, settings), '--logLevel',
                  'DEBUG', '--targetTime', '7', container_engine=engine)
    script = site._job(RunRequest('wf', Path(run), RunSettings(runner, f'{run}/{outdir}')), settings, ())
    words = shlex.split(script.splitlines()[-1])
    argv = words[1:words.index('|')]
    os.makedirs(f'{run}/toil/work')
    opts = get_options(argv[1:])
    assert argv[0] == '/opt/run/bin/toil-cwl-runner'
    assert (opts.max_jobs, opts.clean, opts.defaultMemory, opts.cwl_default_ram, opts.logLevel, opts.targetTime) == (
        max_parallel,
        clean,
        4 * 2**30,
        False,
        'DEBUG',
        7,
    )
    assert (opts.bypass_file_store, opts.rm_tmpdir, opts.workDir, opts.tmpdir_prefix, opts.tmp_outdir_prefix) == (
        True,
        False,
        f'{run}/toil/work',
        f'{run}/toil/tmp/t',
        f'{run}/toil/tmp/o',
    )
    assert (opts.singularity, opts.user_space_docker_cmd) == (engine == 'singularity', {'podman': 'podman'}.get(engine))
    assert (opts.outdir, opts.jobStore, opts.cwltool, opts.cwljob) == (
        f'{run}/{outdir}',
        f'file:{run}/jobStore_wf',
        f'{run}/wf.cwl',
        [f'{run}/wf_inputs.yml'],
    )
    header = dict(
        line.removeprefix('#SBATCH --').partition('=')[::2]
        for line in script.splitlines()
        if line.startswith('#SBATCH')
    )
    block = site._block(run, settings, Nextflow())
    assert block['executor'] == {'queueSize': str(opts.max_jobs)}
    if placement is None:
        assert (opts.batchSystem, opts.batch_logs_dir, header, list(block), site._before(Nextflow())) == (
            'single_machine',
            None,
            {},
            ['executor'],
            [],
        )
        return
    queue = f"'{opts.slurm_partition}'"
    options = f"'{opts.slurm_args}'"
    if opts.slurm_gpu_partition:
        queue = f"{{ task.accelerator ? '{opts.slurm_gpu_partition}' : {queue} }}"
        options = f"{{ {options} + (task.accelerator ? ' --gres=gpu:' + task.accelerator.request : '') }}"
    assert block['process'] == {
        'executor': "'slurm'",
        'queue': queue,
        'time': f"'{opts.slurm_time}s'",
        'memory': f"'{opts.defaultMemory // 2**30} GB'",
        'clusterOptions': options,
    }
    account = [f'--account={placement["account"]}'] if 'account' in placement else []
    assert (
        opts.batchSystem,
        opts.batch_logs_dir,
        opts.slurm_partition,
        opts.slurm_gpu_partition,
        shlex.split(opts.slurm_args),
        opts.slurm_time,
    ) == (
        'slurm',
        f'{run}/batch',
        placement['steps_partition'],
        placement.get('gpu_partition'),
        ['--comment=sophios:wf-1', *account],
        fake_slurm.seconds(placement['steps_time']),
    )
    lines = {'account': 'account', 'partition': 'partition', 'time': 'time', 'mem': 'memory', 'cpus-per-task': 'cpus'}
    assert header == {
        'job-name': 'wf-1',
        'comment': 'sophios:wf-1',
        'output': f'{run}/run.log',
        'error': f'{run}/run.log',
        'open-mode': 'append',
        'chdir': run,
        'no-requeue': '',
        'dependency': 'singleton',
        **({'gres': f'gpu:{placement["gpus"]}'} if 'gpus' in placement else {}),
        **{option: placement[name] for option, name in lines.items() if name in placement},
    }
    unset, sbatch = site._leader(run, script)
    assert sbatch == f'sbatch --parsable {run}/job.sh' and set(unset.split()[1:]) == {
        'SBATCH_JOB_NAME',
        'SBATCH_PARTITION',
        'SBATCH_TIMELIMIT',
        'SBATCH_OUTPUT',
        'SBATCH_ERROR',
        'SBATCH_OPEN_MODE',
        'SBATCH_NO_REQUEUE',
        'SBATCH_REQUEUE',
        *(['SBATCH_ACCOUNT'] if 'account' in placement else []),
        *(['SBATCH_MEM_PER_NODE', 'SBATCH_MEM_PER_CPU', 'SBATCH_MEM_PER_GPU'] if 'memory' in placement else []),
        *(['SBATCH_GRES'] if 'gpus' in placement else []),
    }
    assert set(site._before(Nextflow())[0].split()[1:]) == {
        'SBATCH_JOB_NAME',
        'SBATCH_OUTPUT',
        'SBATCH_ERROR',
        'SBATCH_NO_REQUEUE',
        'SBATCH_REQUEUE',
        'SBATCH_SIGNAL',
        'SBATCH_TIMELIMIT',
        'SBATCH_MEM_PER_NODE',
        'SBATCH_MEM_PER_CPU',
        'SBATCH_MEM_PER_GPU',
        'SBATCH_PARTITION',
        'SBATCH_ACCOUNT',
        'SBATCH_GRES',
    }


_UNQUOTED = st.text(st.sampled_from(list('a1_.-/+\'"\\${} \t\n#%')), min_size=1, max_size=8)


@pytest.mark.fast
@budget(25)
@given(_UNQUOTED, st.none() | _UNQUOTED, _UNQUOTED, _UNQUOTED.filter(lambda name: '/' not in name and name != '.'))
def test_each_value_of_nextflows_block_on_slurm_is_one_groovy_string(
    partition: str,
    gpu: str | None,
    account: str,
    run_id: str,
) -> None:
    """Every partition, account, and run ID in `nextflow_on_slurm` is emitted as an injection-safe Groovy string."""
    settings = {
        'max_parallel': '3',
        'steps_partition': partition,
        'steps_time': '1:00',
        'account': account,
        **({'gpu_partition': gpu} if gpu is not None else {}),
    }
    process = _runners.nextflow_on_slurm(f'/r/{run_id}', settings)['process']
    options = f'--comment=sophios:{run_id} --account={account}'
    decoded = {
        name: [_groovy_unescape(lit[1:-1]) for lit in _GROOVY_LITERAL.findall(value)]
        for name, value in process.items()
    }
    assert decoded == {
        'executor': ['slurm'],
        'queue': [partition] if gpu is None else [gpu, partition],
        'time': ['60s'],
        'memory': ['4 GB'],
        'clusterOptions': [options] if gpu is None else [options, ' --gres=gpu:', ''],
    }


_PARTITION = st.sampled_from([None, 'cpu', 'gpu', 'nowhere'])
_TIME = st.sampled_from([None, '45:00', '0-3'])


def _rows(default: str | None, limits: list[str], gpus: int) -> list[list[str]]:
    return [
        [f'{name}*' if name == default else name, limit, 'gpu:2' if name in ('gpu', 'v100')[:gpus] else '(null)']
        for name, limit in zip(['cpu', 'short', 'gpu', 'v100'], limits)
    ]


def _first(*candidates: tuple[str | None, str]) -> tuple[str, str]:
    return next(((value, source) for value, source in candidates if value), ('', candidates[-1][1]))


def _oracle(
    slurm: SlurmSettings,
    variables: tuple[str, str],
    rows: list[list[str]],
    runner: str,
    needs: tuple[int, int, int],
) -> dict[str, tuple[str, str]] | None:
    (partition, limit), (cores, memory, devices) = variables, needs
    limits = {name.rstrip('*'): row_limit for name, row_limit, _ in rows}
    gpus = [name.rstrip('*') for name, _, gres in rows if gres != '(null)']
    default = next((name[:-1] for name, _, _ in rows if name.endswith('*')), None)
    run = _first(
        (slurm.partition, 'SlurmSettings(partition=...)'),
        (partition, 'your SBATCH_PARTITION'),
        (default, "the cluster's default"),
    )
    gpu = _first(
        (slurm.gpu_partition, 'SlurmSettings(gpu_partition=...)'),
        (gpus[0] if len(gpus) == 1 else None, 'the one partition with GPUs'),
    )
    toil = runner == Toil.name
    chosen = {'partition': gpu if devices and not toil else run}
    if toil:
        chosen['steps_partition'] = _first(
            (slurm.steps_partition, 'SlurmSettings(steps_partition=...)'),
            (run[0], "the run's partition"),
        )
        chosen.update({'gpu_partition': gpu} if devices else {})
    if any(name not in limits for name, _ in chosen.values()):
        return None
    chosen['time'] = _first(
        (slurm.time, 'SlurmSettings(time=...)'),
        (limit, 'your SBATCH_TIMELIMIT'),
        (limits[chosen['partition'][0]], "the partition's longest"),
    )
    if chosen['time'][0] in ('UNLIMITED', 'infinite'):
        return None
    if slurm.memory or (memory and not toil):
        chosen['memory'] = _first(
            (slurm.memory, 'SlurmSettings(memory=...)'),
            (f'{memory}M', "the largest step's ramMin"),
        )
    if toil:
        steps = [chosen['steps_partition'][0], *([gpu[0]] if devices else [])]
        limited = [(limits[name], "the shortest limit of the steps' partitions") for name in steps]
        chosen['steps_time'] = _first(
            (slurm.steps_time, 'SlurmSettings(steps_time=...)'),
            min([(chosen['time'][0], "the run's time"), *limited],
                key=lambda given_lim: fake_slurm.seconds(given_lim[0])),
        )
    else:
        chosen['cpus'] = (str(cores), "the largest step's coresMin")
        chosen.update({'gpus': (str(devices), "the largest step's cudaDeviceCountMin")} if devices else {})
    return chosen


@pytest.mark.fast
@budget(300)
@given(
    st.builds(
        SlurmSettings,
        partition=_PARTITION,
        time=_TIME,
        memory=st.sampled_from([None, '8G']),
        steps_partition=_PARTITION,
        steps_time=_TIME,
        gpu_partition=_PARTITION,
    ),
    st.tuples(st.sampled_from(['', 'short', 'a,b']), st.sampled_from(['', '0-02:00:00', 'UNLIMITED'])),
    st.builds(
        _rows,
        st.sampled_from([None, 'cpu', 'short', 'gpu']),
        st.lists(st.sampled_from(['30:00', '2:00:00', '0-12', '1-00:00:00', 'infinite']), min_size=4, max_size=4),
        st.integers(0, 2),
    ),
    st.sampled_from([Toil.name, Cwltool.name]),
    st.tuples(st.integers(1, 4), st.sampled_from([0, 300]), st.integers(0, 2)),
)
@example(SlurmSettings(), ('', ''), _rows('cpu', ['2:00:00', '1:00:00', '30:00', '30:00'], 1), Toil.name, (1, 0, 1))
def test_a_run_goes_where_its_settings_say_else_where_slurms_conventions_put_it(
    slurm: SlurmSettings,
    variables: tuple[str, str],
    rows: list[list[str]],
    runner: str,
    needs: tuple[int, int, int],
) -> None:
    """`_slurm.placement` matches the fallback oracle across `SlurmSettings`, `SBATCH_*`, and `sinfo -a`."""
    problems, chosen = _slurm.placement(rows, variables, slurm, runner, needs, 'h')
    expected = _oracle(slurm, variables, rows, runner, needs)
    assert (chosen, bool(problems)) == (expected or {}, expected is None)
    if runner == Toil.name:
        assert _slurm.placement(rows, variables, slurm, Nextflow.name, needs, 'h') == (problems, chosen)


_CPU = 'normal*|2-00:00:00|(null) short|30:00|(null)'
_EDGES: list[tuple[SlurmSettings, tuple[str, str, str], str, str, tuple[int, int, int], Any]] = [
    (
        SlurmSettings(),
        ('lab', '', ''),
        f'sinfo: warning: a|b is old {_CPU}',
        Cwltool.name,
        (1, 0, 0),
        {'partition': 'normal', 'time': '2-00:00:00', 'cpus': '1', 'account': 'lab'},
    ),
    (SlurmSettings(), ('', '', ''), 'p*|n/a|(null)', Toil.name, (1, 0, 0), ['time']),
    *(
        (SlurmSettings(), ('', partition, ''), rows, Toil.name, (1, 0, gpu), [named])
        for partition, rows, gpu, named in [
            ("p'q", f"{_CPU} p'q|1:00:00|(null)", 0, 'partition'),
            ('', "p'q*|1:00:00|(null)", 0, 'partition'),
            ('', "cpu*|1-0|(null) p'q|2:00:00|gpu:1", 1, 'gpu_partition'),
        ]
    ),
    (
        SlurmSettings(time='1:00:00', steps_partition='odd'),
        ('', '', ''),
        'normal*|1:00:00|(null) odd|n/a|(null)',
        Toil.name,
        (1, 0, 0),
        ['steps_time'],
    ),
]


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize(('slurm', 'variables', 'rows', 'runner', 'needs', 'expected'), _EDGES)
def test_a_run_is_placed_from_what_slurm_and_your_profile_say_as_they_say_it(
    monkeypatch: pytest.MonkeyPatch,
    slurm: SlurmSettings,
    variables: tuple[str, str, str],
    rows: str,
    runner: str,
    needs: tuple[int, int, int],
    expected: Any,
) -> None:
    """`Slurm._place` parses `sinfo` output and rejects unsafe `SBATCH_*` / partition values with `E403`."""
    monkeypatch.setattr(_slurm, 'workflow_resource_summary', lambda _wf: (needs, ()))
    probe_lines = ['0 slurm 24.05'] * 4 + [f'0 {rows}', *variables, '', '']
    problems, chosen = sites.Slurm('ssh://h', runs='/r', bin='/b')._place(
        probe_lines, slurm=slurm, runner=runner, workflow=Workflow('stub').to_kernel()
    )
    named = [
        re.findall(r'SlurmSettings\((\w+)=', problem.message)[-1]
        for problem in problems
        if problem.code is Code.E403
    ]
    assert len(named) == len(problems) and (named or {name: value for name, (value, _) in chosen.items()}) == expected


@pytest.mark.fast
@pytest.mark.parametrize(
    ('tools', 'needs'),
    [
        (('needs_ram', 'needs_cores'), (3, 300, 0)),
        (('needs_js_ram',), (4, 0, 0)),
        (('needs_js_gpu', 'needs_gpu2'), (1, 0, 2)),
        (('needs_gpu',), (1, 0, 1)),
    ],
)
def test_a_runs_one_job_asks_for_the_most_any_step_states(
    tools: tuple[str, ...],
    needs: tuple[int, int, int],
) -> None:
    """`workflow_resource_summary` aggregates peak cores (>=1), memory MiB, and GPUs across steps."""
    wf_in = Inputs(**{f's{at}_source': types.File for at in range(len(tools))})
    steps = [
        Step(f's{at}', load_core_tool(name)).bind(source=getattr(wf_in, f's{at}_source'))
        for at, name in enumerate(tools)
    ]
    workflow = Workflow('site', inputs=wf_in, steps=steps, outputs=Outputs(out=steps[-1].out))
    assert workflow_resource_summary(workflow.to_kernel())[0] == needs
    if tools == ('needs_gpu',):
        ct_sized = abt.CodeTask(
            'sized', 'python', 'os.path.basename', (), (),
            needs=abt.Needs(cores=4, memory_bytes=512 * 1024 * 1024, gpus=2),
        )
        ct_nomem = abt.CodeTask('nomem', 'python', 'os.path.basename', (), ())
        ct_wf = abt.Workflow(
            'ct_res', (),
            (
                abt.Binding('a', abt.CallExpr(ct_sized, ()), abt.StepMeta('a')),
                abt.Binding('b', abt.CallExpr(ct_nomem, ()), abt.StepMeta('b')),
            ),
            (),
        )
        peak, missing = workflow_resource_summary(ct_wf)
        assert peak == (4, 512, 2) and [step for step, _ in missing] == ['b']


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_a_step_declares_memory_exactly_when_cwltools_lookup_which_toil_asks_finds_it() -> None:
    """`CwlImporter` detects `ramMin`/`ramMax` across requirements and hints identically to `cwltool.load_tool`."""
    from cwltool.context import LoadingContext
    from cwltool.load_tool import load_tool
    from cwltool.workflow import default_make_tool

    kinds: list[Any] = [None, {'coresMin': 1}, {'ramMin': 100}, {'ramMax': 100}]
    spellings = {
        'map': lambda body: {'ResourceRequirement': body},
        'list': lambda body: [{'class': 'ResourceRequirement', **body}],
        'after another': lambda body: [{'class': 'ResourceRequirement', 'coresMin': 2}, {'class': 'ResourceRequirement', **body}],
    }
    importer = CwlImporter()
    for own, hint, spelling in itertools.product(kinds, kinds, spellings.values()):
        tool: dict[str, Any] = {
            'cwlVersion': 'v1.2',
            'class': 'CommandLineTool',
            'baseCommand': 'true',
            'inputs': [],
            'outputs': [],
            **{section: spelling(body) for section, body in [('requirements', own), ('hints', hint)] if body},
        }
        task, diags = importer.load_string(syntax.dump_yaml(tool), 'tool')
        assert not diags and task is not None and hasattr(task, 'needs')
        context = LoadingContext({'construct_tool_object': default_make_tool})
        req = load_tool({**copy.deepcopy(tool), 'id': 'file:///tool.cwl'},
                        context).get_requirement('ResourceRequirement')[0] or {}
        assert (getattr(task, 'needs').memory_bytes is not None) is ('ramMin' in req or 'ramMax' in req), tool


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
@pytest.mark.parametrize('clean', [None, 'always', 'onError', 'onSuccess', 'never'])
@pytest.mark.parametrize('code', [0, 1, 143])
def test_the_leader_records_its_exit_last_once_its_scratch_is_gone_and_a_run_that_did_not_succeed_left_nothing(
    tmp_path: Path,
    clean: str | None,
    code: int,
) -> None:
    """The leader EXIT trap removes Toil scratch per `--clean`, empties `outdir` on non-zero exit, and writes `exit`."""
    for folder in ('toil/tmp', 'toil/work', f'{_HOSTILE}/locked'):
        (tmp_path / folder / 'locked').mkdir(parents=True)
        (tmp_path / folder / 'locked' / 'out.txt').touch()
        (tmp_path / folder / 'locked').chmod(0o500)
    trap = _runners._recorded(str(tmp_path), clean, str(tmp_path / _HOSTILE))
    assert subprocess.run(['bash', '-c', f'trap {shlex.quote(trap)} EXIT; exit {code}'], check=False).returncode == code
    removed = clean == 'always' or (clean == 'onSuccess' and code == 0) or (clean == 'onError' and code != 0)
    assert sorted(os.listdir(tmp_path / 'toil')) == ([] if removed else ['tmp', 'work'])
    assert os.listdir(tmp_path / _HOSTILE) == (['locked'] if code == 0 else [])
    assert sorted(os.listdir(tmp_path)) == [_HOSTILE, 'exit', 'toil'] and (tmp_path / 'exit').read_text() == f'{code}\n'


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
def test_run_log_is_only_added_to_whoever_writes_it(tmp_path: Path) -> None:
    """`run.log` appends login-profile output, runner output, and EXIT trap output while ignoring `SIGHUP`."""
    run, runner = tmp_path / 'run', tmp_path / Toil.name
    (tmp_path / '.bash_profile').write_text(
        '[ -n "${BASH_EXECUTION_STRING-}" ] || echo profile\n'
        'if [ -n "${BASH_EXECUTION_STRING-}" ]; then '
        'mkdir() { kill -HUP $$; command mkdir "$@"; }; fi\n',
        encoding='utf-8',
    )
    runner.write_text('#!/bin/sh\necho runner\nrmdir toil/tmp\n', encoding='utf-8')
    runner.chmod(0o755)
    machine = sites.Machine('ssh://localhost', runs=str(tmp_path), bin=str(tmp_path))
    job = machine._job(RunRequest('wf', run, RunSettings(Toil(), f'{run}/out')), {'clean': 'always'}, ())
    with _local(tmp_path):
        _ssh._call(
            machine.url,
            machine._start(str(run), {'outdir': [f'{run}/out', "the run's own folder"]}, {'job.sh': job}),
        )
    while not (run / 'exit').exists():
        time.sleep(0.1)
    lines = (run / 'run.log').read_text(encoding='utf-8').splitlines()
    assert lines[:2] == ['profile', 'runner'] and len(lines) == 3 and 'toil/tmp' in lines[2]

    # Secret-bearing CWL/Toil job.sh uses --enable-ext and pipes stdin (`-`) with zero temp files or EXIT-trap conflicts.
    sec_run = tmp_path / 'sec_run'
    sec_val = 'SITE_SECRET_998877'
    (tmp_path / '.bash_profile').write_text(f'export API_TOKEN={shlex.quote(sec_val)}\n', encoding='utf-8')
    runner.write_text(
        '#!/bin/sh\n'
        'last=""\nfor a in "$@"; do last="$a"; done\n'
        '[ "$last" = "-" ] || exit 2\n'
        'python3 -c \'import json,sys; d=json.load(sys.stdin); print("GOT:"+d["_secret_API_TOKEN"])\'\n',
        encoding='utf-8',
    )
    runner.chmod(0o755)
    sec_job = machine._job(
        RunRequest('wf', sec_run, RunSettings(Toil(), f'{sec_run}/out'), secrets=(('API_TOKEN', '_secret_API_TOKEN'),)),
        {'clean': 'always'},
        (),
    )
    assert '--enable-ext' in sec_job and 'mktemp' not in sec_job and sec_val not in sec_job
    with _local(tmp_path):
        _ssh._call(
            machine.url,
            machine._start(
                str(sec_run),
                {'outdir': [f'{sec_run}/out', "the run's own folder"]},
                {'job.sh': sec_job, 'wf_inputs.yml': '{}\n'},
            ),
        )
    while not (sec_run / 'exit').exists():
        time.sleep(0.1)
    assert (sec_run / 'exit').read_text(encoding='utf-8') == '0\n'
    assert (sec_run / 'stdout').read_text(encoding='utf-8').strip() == f'GOT:{sec_val}'

    # Unset secret on macOS/Linux bash must exit non-zero and record non-zero in `<run>/exit`.
    miss_run = tmp_path / 'miss_sec_run'
    (tmp_path / '.bash_profile').write_text('unset API_TOKEN\n', encoding='utf-8')
    miss_job = machine._job(
        RunRequest(
            'wf',
            miss_run,
            RunSettings(Toil(), f'{miss_run}/out'),
            secrets=(('API_TOKEN', '_secret_API_TOKEN'),),
        ),
        {'clean': 'always'},
        (),
    )
    with _local(tmp_path):
        _ssh._call(
            machine.url,
            machine._start(
                str(miss_run),
                {'outdir': [f'{miss_run}/out', "the run's own folder"]},
                {'job.sh': miss_job, 'wf_inputs.yml': '{}\n'},
            ),
        )
    while not (miss_run / 'exit').exists():
        time.sleep(0.1)
    assert (miss_run / 'exit').read_text(encoding='utf-8').strip() != '0'


@pytest.mark.fast
@pytest.mark.parametrize(
    ('folder', 'relative_to', 'normalized'),
    [
        (None, None, None),
        ('/lab/out', None, '/lab/out'),
        ('results', '/lab', '/lab/results'),
        ('a/../b/', '/lab', '/lab/b'),
        ('//x//y/', None, '/x/y'),
        ('.', '/lab/', '/lab'),
        ('../up', '/lab/p', '/lab/up'),
        ('/..', None, '/'),
        (f'{_HOSTILE_FOLDER}/', '/lab', f'/lab/{_HOSTILE_FOLDER}'),
    ],
)
def test_the_output_folder_is_read_as_the_compute_service_reads_it(
    folder: str | None,
    relative_to: str | None,
    normalized: str | None,
) -> None:
    """`site_config` normalizes `outdir` against `relative_to` identically to the compute service."""
    config = RunConfig(folder) if relative_to is None else RunConfig(folder).relative_to(relative_to)
    slurm = SlurmSettings(partition='p', time='1')
    assert _site.site_config(config.log_level('INFO')) == (normalized, relative_to, 'INFO', SlurmSettings())
    assert _site.site_config(config.slurm_settings(slurm)) == (normalized, relative_to, 'INFO', slurm)


@pytest.mark.fast
def test_a_site_runs_cwltool_no_older_than_sophios_requires_and_has_a_runner_for_every_target() -> None:
    """`_runners.OLDEST['cwltool']` matches `pyproject.toml`, and `sites.__all__` exports all public site types."""
    assert sites.__all__ == ['Machine', 'Run', 'RunConfig', 'Slurm', 'SlurmSettings']
    project = tomllib.loads((Path(__file__).resolve().parents[3] / 'pyproject.toml').read_text(encoding='utf-8'))
    (required,) = [dep for dep in project['project']['dependencies'] if dep.startswith('cwltool>=')]
    assert '.'.join(map(str, _runners.OLDEST[Cwltool.name])) == required.removeprefix('cwltool>=')
    assert set(_runners.DEFAULT_RUNNER) == {'cwl', 'nextflow'}
    assert set(_runners.OLDEST) == {runner.name for runner in runners.RUNNERS} == set(_runners.ON_A_MACHINE)


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
def test_slurm_is_asked_for_the_runs_own_jobs_and_no_one_elses(tmp_path: Path, slurm: Path) -> None:
    """`Slurm` scopes `squeue`, `sacct`, and `scancel` to this run's comment/name and decides nothing on outage."""
    a, c, d = (tmp_path / f'site-20261109T000000-0000000{name}' for name in 'acd')
    for folder in (a, c, d):
        folder.mkdir()
    (a / 'run.json').write_text(
        json.dumps(
            {
                'id': a.name,
                'site': 'Slurm',
                'workflow': 'site',
                'target': 'cwl',
                'runner': [Toil.name, ''],
                'flags': [],
                'outdir': [str(a / 'out'), ''],
            }
        ),
        encoding='utf-8',
    )
    os.utime(a / 'run.json', (time.time() - 86400,) * 2)
    (d / 'exit').write_text('0\n', encoding='utf-8')
    for number, name, job in [
        (101, a.name, {}),
        (102, 'toil_job_1', {}),
        (103, a.name, {'user': 'other'}),
        (104, d.name, {'comment': f'sophios:{d.name}'}),
        (105, c.name, {'user': 'other'}),
    ]:
        fake_slurm.enqueue(slurm, number, name, **{'comment': f'sophios:{a.name}', **job})
    machine = sites.Slurm('ssh://localhost', runs=str(tmp_path))
    lost = SophiosError.error(Code.E503, 'x')
    acts = (Decision(RunState.FAILED, 'x', empty=True, cancel=('102',)), Decision(RunState.FAILED, 'x', stop=True))
    held = [f'unfinished {_ssh._q(str(run))} && echo yes || echo no' for run in (a, c, d)]

    def ask(*lines: str) -> bytes:
        return _ssh._call(machine.url, '\n'.join(lines))

    with _local():
        reply = _ssh._Said(ask(f'cd {_ssh._q(str(a))}', *machine._asked(a.name)))
        assert [job.id for job in machine._queue(a.name, reply, int(time.time()))()] == ['101', '102', '101']
        assert machine._again(machine.attach(a.name), '', lost) == b'101\n'
        assert ask(machine._unfinished(), *held).split() == [b'yes', b'no', b'no']
        (slurm / 'broken').write_text('squeue', encoding='utf-8')
        assert ask(machine._unfinished(), *held).split() == [b'yes', b'yes', b'no']
        for broken in ('squeue', 'sacct'):
            (slurm / 'broken').write_text(broken, encoding='utf-8')
            reply = _ssh._Said(ask(f'cd {_ssh._q(str(a))}', *machine._asked(a.name)))
            with pytest.raises(SophiosError, match=rf'\[E503\].* {broken} exited'):
                machine._queue(a.name, reply, int(time.time()))()
        (a / 'out').mkdir()
        (a / 'out' / 'kept').touch()
        (slurm / 'broken').write_text('scancel', encoding='utf-8')
        for decision in acts:
            with pytest.raises(SophiosError):
                machine.attach(a.name)._act(decision)
        assert not (a / 'leader').exists() and not (a / 'reason').exists() and os.listdir(a / 'out') == ['kept']
        (slurm / 'broken').unlink()
        for decision in acts:
            machine.attach(a.name)._act(decision)
    assert sorted(path.name for path in slurm.glob('cancel-*')) == ['cancel-101', 'cancel-102']
    assert (os.readlink(a / 'leader'), (a / 'reason').read_text(), os.listdir(a / 'out')) == ('cancelled', 'x', [])


@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
def test_site_start_keeps_nextflow_bin_executable(tmp_path: Path) -> None:
    """Staging a Nextflow bundle remotely restores the executable bit on `nextflow_<name>/bin/*`."""
    run = tmp_path / 'run'
    machine = sites.Machine('ssh://localhost', runs=str(tmp_path), bin=str(tmp_path))
    files = {'job.sh': '#!/bin/sh\nexit 0\n', 'nextflow_c/bin/greet.sh': '#!/bin/sh\necho hi\n'}
    with _local(tmp_path):
        _ssh._call(machine.url, machine._start(str(run), {'outdir': [f'{run}/out', "the run's own folder"]}, files))
    assert os.access(run / 'nextflow_c' / 'bin' / 'greet.sh', os.X_OK)


@pytest.mark.skipif(sys.platform == 'win32', reason=_WINDOWS)
def test_status_never_returns_completed_without_ended_at(tmp_path: Path) -> None:
    """If `exit` appears mid-poll, `Run.status()` never caches `COMPLETED` with `ended_at=None`."""
    run = tmp_path / 'site-race'
    run.mkdir()
    (run / 'run.json').write_text(
        json.dumps({
            'id': run.name, 'site': 'Machine', 'workflow': 'site', 'target': 'cwl',
            'runner': [Cwltool.name, ''], 'flags': [], 'outdir': [str(run / 'out'), ''],
        }),
        encoding='utf-8',
    )
    (run / 'stdout').write_text('{}\n', encoding='utf-8')
    real_stat = shutil.which('stat')
    assert real_stat is not None
    shim_dir = tmp_path / 'shim'
    shim_dir.mkdir()
    shim = shim_dir / 'stat'
    shim.write_text(
        f'#!/bin/sh\n'
        f'if {shlex.quote(real_stat)} "$@"; then exit 0; fi\n'
        f'for a in "$@"; do\n'
        f'  if [ "$a" = "exit" ]; then printf "0\\n" > exit; fi\n'
        f'done\n'
        f'exit 1\n',
        encoding='utf-8',
    )
    shim.chmod(0o755)
    (tmp_path / '.bash_profile').write_text(f'export PATH={shlex.quote(str(shim_dir))}:$PATH\n', encoding='utf-8')
    machine = sites.Machine('ssh://localhost', runs=str(tmp_path))
    leader = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)', f'/{run.name}/job.sh'])
    try:
        os.symlink(str(leader.pid), run / 'leader')
        with _local(tmp_path):
            handle = machine.attach(run.name)
            first = handle.status()
            assert first.state is not RunState.COMPLETED or first.ended_at is not None
            second = handle.status()
    finally:
        leader.terminate()
        leader.wait()
    assert second.state is RunState.COMPLETED and second.ended_at is not None
