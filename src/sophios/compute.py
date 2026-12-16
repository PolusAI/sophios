"""Run a workflow on a Slurm cluster, through the cluster's compute service (the slurm driver).

A core feature, but not part of the Python API: `sophios.api.python` neither exports nor knows it. It takes a
`Workflow` built with that API, compiles it, to CWL, which the service runs with Toil, or, with `target='nextflow'`,
to a Nextflow pipeline, which it runs with Nextflow, and sends it with its inputs as one request:

    from sophios.compute import RunConfig, Service, SlurmSettings

    service = Service('ssh://login.cluster.example.org')  # your own ssh, to the service's socket there
    config = RunConfig('results/run7').relative_to('/projects/lab').slurm_settings(SlurmSettings(time='2:00:00'))
    run = service.submit(workflow, config)
    status = run.wait()

A `RunConfig`, the one a local run and a site take too, is everything of the request but the workflow and its
inputs: the folder it may be made with is where the outputs go, `relative_to` is the request's `basepath`, its
`SlurmSettings` the request's `leader` and `steps` (`SLURM_FIELDS`), and `log_level` its `logLevel`; without one,
the run takes the service's settings.

A `Run` is followed as the local `RunHandle` of `Workflow.start()` is: `status`, `wait`, `outputs`, `logs` and
`cancel`. `Service.attach` follows a run from any session or machine; the run goes on in Slurm whatever happens to
the session.

Every path goes as written, and the service, not Sophios, reads it on the cluster and refuses what it cannot read
there, `~` and `$VARIABLE`s included. A path a tool reads is a path on the cluster, absolute or relative to
`relative_to`, or an http(s) URL. Every output lands in one folder, the outputs folder, under its own name: the one
`RunConfig(folder)` names, relative to `relative_to` when one is set, which then requires it, else absolute; or,
without one, and so without `relative_to`, the run's own folder on the cluster. An output folder (a Directory input a
tool writes into and returns) given as a name, such as `segmentation`, is made in the run, never read against
`relative_to`, and lands in the outputs folder under that name; one given as an absolute path is written there by its
tool, in place, never copied, on CWL alone. A run's output folders are all names or all absolute paths, and a run
that writes them in place returns them alone, and plain values, and names no outputs folder, so no `relative_to`. The
request's shape is `run-request.schema.json`, a copy of the service's own: Sophios checks every request against it
before sending, and the service again on arrival.
"""
import contextlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import weakref
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Final, Protocol
from urllib.parse import quote, urlsplit

import requests
import urllib3
from jsonschema import Draft202012Validator

from . import diagnostics
from .doors.nextflow import NextflowBackdoor, ServiceBundle
from .doors.protocols import Refused
from .kernel import abt
from .runners import (  # SlurmSettings is re-exported
    InputValues,
    RunConfig,
    SlurmSettings,
    read_config,
    unwrap_inputs,
)
from .runtime._bundle import (
    coerce_runtime_val,
    inline_cwl_artifact,
    lower_for_runtime,
    runner_job_inputs,
)
from .runtime.backends import cwl_objects
from .runtime.status import RunState, RunStatus, StepStatus
from .settings import SCHEMA, request_field, schema_problem, slurm_jobs, slurm_problems

type Json = dict[str, Any]


class _WorkflowLike(Protocol):
    name: str

    def to_kernel(self) -> abt.Workflow: ...


#: The major version of the service's contract (its openapi.json's `info.version`) this Sophios speaks.
CONTRACT: Final = 3
#: How often a waiting run's status is read, in seconds: the service asks clients to wait at least 10 s.
POLL: Final = 10.0
#: How long a call is made again while the service cannot be reached or is busy, and `Run.cancel` waits for the run
#: to end, in seconds.
PATIENCE: Final = 300.0
#: How often a call is made again meanwhile, in seconds: the Retry-After the service sends with every 503.
_RETRY: Final = 5.0
#: How long a call may take to connect, and to answer: a submission asks Slurm several times, 30 s each at most,
#: so it gets longer than the other calls, lest a slow but healthy one be sent again while it is still going on.
_TIMEOUT: Final = (10.0, 60.0)
_SUBMIT_TIMEOUT: Final = (10.0, 300.0)
_ENDED: Final = (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED)
#: The socket the service listens on on a service node, as its README sets it up: the one `ssh://host` reaches.
SOCKET: Final = '/run/slurm-driver/api.sock'
#: The host every call names, in its URL and its Host header: the calls go over the socket alone.
_HOST: Final = 'slurm-driver'

_VALIDATOR: Final = Draft202012Validator(SCHEMA)

#: What a run id may not hold, made "-": the service's id rule is letters, digits, ".", "_" and "-".
_NOT_IN_ID: Final = re.compile(r'[^A-Za-z0-9._-]')


class ComputeError(Exception):
    """A call to the compute service that could not do what was asked: `code`, which each subclass names, says
    which, and `messages` holds every problem, a line each.

    The codes are this module's own, `cmp001` and `cmp002` (docs/execution/compute-service.md), and not Sophios's error codes: a
    ComputeError is never a `SophiosError`.
    """

    code: ClassVar[str]

    def __init__(self, *messages: str) -> None:
        super().__init__('\n'.join(f'[{self.code}] {message}' for message in messages))
        self.messages = messages


class RequestRefused(ComputeError):
    """A request Sophios refused before sending it, or the service refused; every problem is a line."""

    code = 'cmp001'


class ServiceUnavailable(ComputeError):
    """Sophios runs on Windows itself, the URL is not one the service is reached at, ssh could not be run, failed
    before it forwarded the socket or has ended since, the `Service` is closed, or the service could not be reached,
    stayed busy, failed, speaks another contract, or something else answered in its place."""

    code = 'cmp002'


def new_run_id(name: str, now: datetime | None = None) -> str:
    """A new id for a run of the workflow `name`: `<name>-<UTC yyyymmddThhmmss>-<4 hex>`, fitted to the id rule."""
    stamp = (now or datetime.now(timezone.utc)).strftime('%Y%m%dT%H%M%S')
    # The suffix takes 21 of the 128 characters the rule allows; an id starts with a letter or a digit.
    base = _NOT_IN_ID.sub('-', name).lstrip('._-')[:107] or 'run'
    return f'{base}-{stamp}-{secrets.token_hex(2)}'


def _cwl_service_inputs(job: Mapping[str, Any]) -> Json:
    def _conv(val: Any) -> Any:
        match val:
            case {'class': 'File' | 'Directory' as kind, 'path': str() as path, **rest} if 'listing' not in val:
                out: dict[str, Any] = {'class': kind, 'location': path}
                if 'secondaryFiles' in rest and isinstance(rest['secondaryFiles'], list):
                    out['secondaryFiles'] = [_conv(s) for s in rest['secondaryFiles']]
                return out
            case list():
                return [_conv(it) for it in val]
            case dict():
                return {k: _conv(v) for k, v in val.items()}
        return val

    return {k: _conv(v) for k, v in job.items()}


def build_request(
    workflow: _WorkflowLike | abt.Workflow,
    config: RunConfig | None = None,
    *,
    inputs: InputValues | None = None,
    target: str = 'cwl',
) -> Json:
    """Build the validated `POST /runs` JSON payload for `workflow` on `target` (`'cwl'` or `'nextflow'`)."""
    if target not in ('cwl', 'nextflow'):
        raise ValueError(f'unknown target {target!r}; the targets are cwl, nextflow')
    raw_inputs, _ = unwrap_inputs(inputs)
    abt_wf = workflow if isinstance(workflow, abt.Workflow) else workflow.to_kernel()

    if target == 'nextflow':
        ports = {p.name: p for p in abt_wf.inputs}
        given_raw = dict(raw_inputs or {})
        unknown = sorted(set(given_raw) - set(ports))
        if unknown:
            raise diagnostics.SophiosError.error(
                diagnostics.Code.E201,
                f"Unknown workflow input(s): {', '.join(unknown)}",
            )
        coerced = {
            k: coerce_runtime_val(v, ports[k].typ, port_name=k)
            for k, v in given_raw.items()
        }
        svc = NextflowBackdoor().compile_service(abt_wf, inputs=coerced)
        if isinstance(svc, Refused):
            raise diagnostics.SophiosError(svc.diagnostics)
        compiled: Json = {'files': {'main.nf': svc.script}}
        req_inputs = _params(svc)
    else:
        lowered = lower_for_runtime(
            abt_wf,
            target='cwl',
            inputs=raw_inputs,
            resolve_relative=False,
        )
        inlined_doc, _ = inline_cwl_artifact(lowered.artifact)
        compiled = inlined_doc
        req_inputs = _cwl_service_inputs(lowered.bound_inputs)

    return request_for(new_run_id(abt_wf.name), compiled, req_inputs, config, target=target)


def request_for(run_id: str, workflow: Json, inputs: Json, config: RunConfig | None = None, *,
                target: str = 'cwl') -> Json:
    """Assemble and schema-validate a compute service request payload for `run_id`."""
    if target not in ('cwl', 'nextflow'):
        raise ValueError(f'unknown target {target!r}; the targets are cwl, nextflow')
    engine = {'engine': 'nextflow'} if target == 'nextflow' else {}
    read = read_config(config, local=False)
    given = {'workflowOutDir': read.out_dir, 'basepath': read.relative_to, 'logLevel': read.log_level}
    request: Json = {'id': run_id, **engine, 'workflow': workflow, 'inputs': inputs,
                     **{field: value for field, value in given.items() if value is not None}, **slurm_jobs(read.slurm)}
    # The folder's and relative_to's problems are read_config's lines, which the schema would say again: with them,
    # the schema judges the rest, and `slurm_problems` the Slurm settings, its lines where the schema's own lines of
    # `leader` and `steps` are, else last; every problem is one line of one refusal.
    problems, slurm = list(read.problems), slurm_problems(read.slurm)
    if read.watches:
        problems.append(
            "the compute service does not run Watch observers yet: run locally or on a site, "
            "or remove RunConfig.watch(...)"
        )
    if read.policy is not None:
        problems.append(
            "the compute service does not apply RunConfig.policy(...) yet: run locally or on a site, "
            "or remove RunConfig.policy(...)"
        )
    for error in _VALIDATOR.iter_errors({field: value for field, value in request.items()
                                         if not (read.problems and field in ('workflowOutDir', 'basepath'))}):
        if list(error.absolute_path)[:1] in (['leader'], ['steps']):
            problems, slurm = [*problems, *slurm], []
        else:
            problems.append(schema_problem(error))
    problems += slurm
    if problems:
        raise RequestRefused(*problems)
    return request


def _params(pipeline: ServiceBundle) -> Json:
    """Normalize `ServiceBundle.params` into compute-service request inputs (`cmp001` on absolute output folders)."""
    folders = pipeline.output_folders
    in_place: list[str] = []

    def sent(name: str, value: Any) -> Any:
        match value:
            case {'class': 'Directory', 'path': str() as path} if name in folders:
                if path.startswith('/'):
                    in_place.append(f'input {name}: {path} is an output folder given an absolute path, which only '
                                    "target='cwl' writes there, in place: give it a name, such as 'masks', and it "
                                    'lands in the outputs folder under that name')
                return {'class': 'Directory', 'basename': path, 'listing': []}
            case {'class': 'File' | 'Directory' as kind, 'path': str() as path}:
                return {'class': kind, 'location': path}
            case {'class': 'File' | 'Directory' as kind, 'location': str() as loc} if name in folders and kind == 'Directory':
                if loc.startswith('/'):
                    in_place.append(f'input {name}: {loc} is an output folder given an absolute path, which only '
                                    "target='cwl' writes there, in place: give it a name, such as 'masks', and it "
                                    'lands in the outputs folder under that name')
                return {'class': 'Directory', 'basename': loc, 'listing': []}
            case list():
                return [sent(name, item) for item in value]
        return value
    params = {name: sent(name, value) for name, value in pipeline.params.items()}
    if in_place:
        raise RequestRefused(*in_place)
    return params


def _forward(url: str) -> tuple['subprocess.Popen[bytes]', str]:
    """Forward `api.sock`, in a new private directory, to the service's socket on the host of `url`,
    `ssh://[user@]host[:port][/socket]`, with the user's own `ssh`, and return it and the directory once what listens
    on that socket answers through it. Its prompts, a password's or a second factor's, go to the terminal, as they do
    for any ssh. It makes its own connection, never one a ControlMaster shares, whose master would keep the forward
    open once this ssh has ended; and it ignores Ctrl-C, which the terminal sends Python and ssh alike, so the forward
    outlives a Ctrl-C in the session.

    Raises:
        ServiceUnavailable: ssh could not be run, ended first, or nothing answered through it, with its own error.
    """
    parts = urlsplit(url)
    remote = parts.path or SOCKET
    directory = Path(tempfile.mkdtemp(prefix='sophios-'))  # only its owner may open it, and the socket in it
    local = str(directory / 'api.sock')
    ssh: 'subprocess.Popen[bytes] | None' = None
    try:
        with (directory / 'ssh.log').open('wb') as log:
            try:
                ssh = subprocess.Popen(
                    ['ssh', '-N', '-o', 'ExitOnForwardFailure=yes', '-o', 'StreamLocalBindUnlink=yes',
                     '-o', 'ControlPath=none', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4',
                     '-L', f'{local}:{remote}', f'ssh://{parts.netloc}'], stdin=subprocess.DEVNULL, stderr=log,
                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
            except OSError as error:  # no ssh to run, as when none is on PATH
                raise ServiceUnavailable(f'ssh could not be run: {error}') from error
        while ssh.poll() is None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                try:
                    probe.connect(local)
                except (FileNotFoundError, ConnectionRefusedError):  # ssh does not listen yet
                    time.sleep(0.1)
                    continue
                probe.settimeout(_TIMEOUT[1])
                with contextlib.suppress(OSError):
                    probe.sendall(b'HEAD / HTTP/1.0\r\n\r\n')
                    if probe.recv(1):
                        return ssh, str(directory)
                break  # ssh listens, but nothing answered on the service's socket through it
        ssh.terminate()
        ssh.wait()
        raise ServiceUnavailable(f'ssh to {parts.netloc} did not forward the compute service\'s socket {remote}:',
                                 *_said_by(directory))
    except BaseException:  # whatever it is, Ctrl-C at a prompt too: ssh, which ignores it, would go on asking
        _unforward(ssh, str(directory))
        raise


def _said_by(directory: Path) -> list[str]:
    """What the ssh forwarding to `directory` wrote on its standard error, a line each."""
    return (directory / 'ssh.log').read_text(encoding='utf-8', errors='replace').splitlines()


def _unforward(ssh: 'subprocess.Popen[bytes] | None', directory: str, http: requests.Session | None = None) -> None:
    """End `ssh`'s forward, when ssh was run, and its directory, once `http`'s connections through it are closed."""
    if http is not None:
        http.close()
    if ssh is not None:
        ssh.terminate()
        ssh.wait()
    shutil.rmtree(directory)


class _SocketConnection(urllib3.connection.HTTPConnection):
    """An HTTP connection over the Unix socket `path`, whatever host it is made for."""

    def __init__(self, *args: Any, path: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.path = path

    def _new_conn(self) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        connection.connect(self.path)
        return connection


class _SocketPool(urllib3.HTTPConnectionPool):
    """A pool of `_SocketConnection`s, each made with the pool's `path`."""

    ConnectionCls = _SocketConnection


class _Socket(requests.adapters.HTTPAdapter):
    """Every call of a session over the Unix socket `path`."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self.pool = _SocketPool(_HOST, path=path)

    def get_connection_with_tls_context(self, request: requests.PreparedRequest, verify: bool | str | None,
                                        proxies: Mapping[str, str] | None = None,
                                        cert: tuple[str, str] | str | None = None) -> urllib3.HTTPConnectionPool:
        return self.pool

    def close(self) -> None:
        super().close()
        self.pool.close()


class _Client:
    """The HTTP calls to one service, which `Service` and every `Run` of it share, over its socket: `url`'s own, or
    the local end of an SSH forward to it, which `close` closes."""

    def __init__(self, url: str) -> None:
        if sys.platform == 'win32':  # no Unix socket there, nor the preexec_fn the forward's ssh is started with
            raise ServiceUnavailable('the compute client needs macOS, Linux or WSL: it reaches the service over a Unix '
                                     'socket, which Python on Windows itself cannot open; run Sophios inside WSL')
        self.url = url
        self.http = requests.Session()
        self.http.trust_env = False  # no proxy, nor .netrc: nothing but the socket is between Sophios and the service
        self.close: 'weakref.finalize[..., _Client]'
        self.forward: 'tuple[subprocess.Popen[bytes], str] | None' = None
        if url.startswith('unix://'):
            self.http.mount('http://', _Socket(url.removeprefix('unix://')))
            self.close = weakref.finalize(self, self.http.close)
        elif url.startswith('ssh://'):
            self.forward = _forward(url)
            self.http.mount('http://', _Socket(str(Path(self.forward[1]) / 'api.sock')))
            self.close = weakref.finalize(self, _unforward, *self.forward, self.http)
        else:
            raise ServiceUnavailable(f'{url} is not where the compute service is: it is reached over SSH, as '
                                     f'ssh://[user@]host[:port][/socket] (the socket by default {SOCKET}), or on '
                                     'its own host, as unix:///socket; http:// and https:// need an HTTPS gateway '
                                     'in front of the service, which there is not yet')
        self.contract: str | None = None

    def call(self, method: str, path: str, *, body: Json | None = None, run: str | None = None,
             timeout: tuple[float, float] = _TIMEOUT) -> requests.Response:
        """`method path`, made again every _RETRY seconds while the service cannot be reached, cuts its answer short or
        answers 502, 503 or 504, for PATIENCE seconds: every call is safe to make again, a POST of the same request
        answering the same run. Any other answer is taken only from the service, which names itself in the Server
        header of every answer.

        Raises:
            ServiceUnavailable: The Service is closed; the service could not be reached, or stayed busy, for PATIENCE
                seconds, or at once once its SSH forward has ended, for the POST of `run` saying the run may exist all
                the same; or something else answered in its place.
        """
        if not self.close.alive:
            raise ServiceUnavailable(f'Service({self.url!r}) is closed: a new one follows its runs again, as '
                                     f'Service({self.url!r}).attach(run id)')
        give_up = time.monotonic() + PATIENCE
        while True:
            said: list[str] = []
            try:
                response = self.http.request(method, f'http://{_HOST}{path}', json=body, timeout=timeout)
                if response.status_code not in (502, 503, 504):
                    break
                why = f'answered {response.status_code}: {_said(response)}, for {PATIENCE:g} s'
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as error:
                why = f'could not be reached ({type(error).__name__}), for {PATIENCE:g} s'
                if self.forward is not None and self.forward[0].poll() is not None:  # nothing reaches it again
                    why = 'could not be reached: ssh ended, and its forward with it; a new Service forwards it again'
                    said, give_up = _said_by(Path(self.forward[1])), 0.0
            if time.monotonic() + _RETRY > give_up:
                lines = [f'the compute service at {self.url} {why}', *said]
                if run is not None:
                    lines.append(f'run {run} may exist all the same: Service({self.url!r}).attach({run!r}) follows it, '
                                 'and the same request sent again never starts a second one')
                raise ServiceUnavailable(*lines)
            time.sleep(_RETRY)
        if not response.headers.get('Server', '').startswith('slurm-driver/'):
            raise ServiceUnavailable(f'{self.url} answered, but not as the compute service: check that it names the '
                                     'socket the service listens on')
        return response

    def answer(self, response: requests.Response) -> Json:
        """The body of a successful answer of the service, which answers in JSON but for a log.

        Raises:
            RequestRefused: 400, 403, 404 or 409: each problem a line, in the service's words, where it is as the
                author wrote it.
            ServiceUnavailable: Any other failure, or an answer that is not JSON.
        """
        body: Json | None = _json(response)
        if body is None:
            raise ServiceUnavailable(f'the compute service at {self.url} answered {response.status_code}, not in JSON')
        if response.ok:
            return body
        if response.status_code not in (400, 403, 404, 409):
            raise ServiceUnavailable(f'the compute service at {self.url} answered {response.status_code}: '
                                     f'{_said(response)}')
        raise RequestRefused(*(f'{request_field(problem["pointer"])}: {problem["message"]}' if problem.get('pointer')
                               else str(problem.get('message')) for problem in _problems(response)))

    def speaks(self) -> None:
        """Read the service's contract, once, and refuse one whose major version is not CONTRACT.

        Raises:
            ServiceUnavailable: It speaks another, or cannot be asked.
        """
        if self.contract is not None:
            return
        version = self.answer(self.call('GET', '/openapi.json'))['info']['version']
        if version.partition('.')[0] != str(CONTRACT):
            raise ServiceUnavailable(f'the compute service at {self.url} speaks contract {version}, '
                                     f'and this Sophios speaks {CONTRACT}: upgrade the older of the two')
        self.contract = version


class Service:
    """The compute service at `url`: `ssh://[user@]host[:port][/socket]` on another host, the socket by default
    SOCKET, a service node's, or `unix:///socket` on this one.

    Over SSH, Sophios runs the user's own `ssh`, so their keys, agent, `~/.ssh/config` and jump hosts apply, and
    Sophios never sees a credential: it forwards a socket in a private temporary directory, no TCP port, to the
    service's, on a connection of its own (never a ControlMaster's), until the Service is closed
    (`with Service(url) as service:`) or the process exits; a Ctrl-C leaves it open. Sophios stores neither the URL
    nor anything else of a service.

    Raises:
        ServiceUnavailable: This is Windows itself, whatever `url` is: the compute client needs macOS, Linux or WSL;
            `url` is neither, http:// and https:// included, which need an HTTPS gateway in front of the service,
            which there is not yet; or ssh could not be run, or ended before it forwarded the socket, with its error.
    """

    def __init__(self, url: str) -> None:
        self._client = _Client(url)

    def __repr__(self) -> str:
        return f'Service({self._client.url!r})'

    def __enter__(self) -> 'Service':
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the SSH forward, if there is one, and every Run of it; the runs go on in Slurm, and a new Service
        follows them."""
        self._client.close()

    def submit(
        self,
        workflow: _WorkflowLike | abt.Workflow,
        config: RunConfig | None = None,
        *,
        inputs: InputValues | None = None,
        target: str = 'cwl',
    ) -> 'Run':
        """Compile `workflow`, validate the service request, and submit it to Slurm.

        Args:
            workflow: A `Workflow` object or Kernel `abt.Workflow`.
            config: Output directory, `relative_to`, and `SlurmSettings` (`RunConfig`).
            inputs: Runtime workflow inputs overriding defaults.
            target: Backend target (`'cwl'` or `'nextflow'`). Nextflow requires service
                contract `3.1.0` or newer.

        Returns:
            A `Run` handle tracking the submitted Slurm job and steps.

        Raises:
            RequestRefused: If compilation/validation fails or the service refuses the
                payload (`400`/`403`/`404`/`409`).
            ServiceUnavailable: If the service cannot be reached or speaks an unsupported
                contract version.
        """
        request = build_request(workflow, config, inputs=inputs, target=target)
        self._client.speaks()
        if target == 'nextflow' and self._client.contract == '3.0.0':
            raise RequestRefused(f'the compute service at {self._client.url} speaks contract 3.0.0, which runs no '
                                 "Nextflow, as 3.1.0 does: upgrade the service, or submit with target='cwl'")
        posted = self._client.call('POST', '/runs', body=request, run=request['id'], timeout=_SUBMIT_TIMEOUT)
        answer = self._client.answer(posted)
        run = Run(self._client, answer)
        print(f'Submitted run {run.id} (Slurm job {answer.get("slurmJobId")}); from anywhere, {run!r} follows it.')
        _show_warnings(run)
        return run

    def attach(self, run_id: str) -> 'Run':
        """Attach to an existing run on this compute service from any session or machine.

        Args:
            run_id: Run identifier returned by `submit()`.

        Returns:
            A `Run` handle for polling status, logs, outputs, or cancellation.

        Raises:
            RequestRefused: If no run with `run_id` exists on the service.
            ServiceUnavailable: If the service cannot be reached.
        """
        self._client.speaks()
        run = Run(self._client, self._client.answer(self._client.call('GET', f'/runs/{quote(run_id, safe="")}')))
        _show_warnings(run)
        return run


class Run:
    """A run on the compute service, made by `Service.submit` and `Service.attach`, never by calling the class.

    Followed as the local `RunHandle` is: `status` asks the service where the run is, and `wait` asks until it
    ends and returns its status, raising nothing for a run that FAILED or was CANCELLED; `outputs` and `logs` say
    what it made and printed; `cancel` stops it. Nothing here ends with the session: the run goes on in Slurm, and
    `Service.attach` follows it from anywhere. `id`, `warnings` and `slurm_job` are a compute run's alone.
    """

    def __init__(self, client: _Client, answer: Json) -> None:
        self._client = client
        self._answer = answer
        #: The run's id: the service's name for it, chosen by Sophios at submission.
        self.id: str = answer['id']

    def __repr__(self) -> str:
        return f'Service({self._client.url!r}).attach({self.id!r})'

    @property
    def slurm_job(self) -> str | None:
        """The Slurm job id of the run's leader, which runs Toil or Nextflow, for `squeue` and `sacct`."""
        job = self._answer.get('slurmJobId')
        return None if job is None else str(job)

    @property
    def warnings(self) -> tuple[str, ...]:
        """What the service warned of when it accepted the run."""
        return tuple(_line(warning) for warning in self._answer.get('warnings') or ())

    def status(self) -> RunStatus:
        """Where the run is now, as the service says.

        Raises:
            RequestRefused: The run is no longer there: the service deletes a run some days after it ends, and says so.
            ServiceUnavailable: The service could not be asked.
        """
        self._answer = self._client.answer(self._client.call('GET', f'/runs/{self.id}'))
        return _status(self._answer)

    def wait(self, timeout: float | None = None) -> RunStatus:
        """Ask every POLL seconds until the run ends, printing a line per change of its state and of each step's.

        A poll's run line comes before its step lines, but the run's end after them, so the end is the last line
        printed. A run that FAILED or was CANCELLED is returned as one: nothing is raised for it. On Ctrl-C the run
        goes on, and how to follow it again is printed.

        Raises:
            TimeoutError: It had not ended within `timeout` seconds; it goes on.
            RequestRefused: As `status` raises it.
            ServiceUnavailable: The service could not be asked.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        shown: tuple[RunState, str | None] | None = None
        steps: dict[str, str] = {}
        try:
            while True:
                status = self.status()
                line = f'{self.id}: {status.state.value}' + (f' ({status.reason})' if status.reason else '')
                if status.state not in _ENDED and (status.state, status.reason) != shown:
                    shown = (status.state, status.reason)
                    print(line)
                for entry in self._answer.get('steps') or ():
                    if steps.get(str(entry.get('slurmJobId'))) != entry.get('state'):
                        steps[str(entry.get('slurmJobId'))] = str(entry.get('state'))
                        print(f'{self.id}: step {_step_name(entry)} {entry.get("state")}')
                if status.state in _ENDED:
                    print(line)
                    return status
                left = POLL if deadline is None else deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f'run {self.id} has not ended within {timeout:g} s; it goes on, and '
                                       f'{self!r}.wait() waits again')
                time.sleep(min(POLL, left))
        except KeyboardInterrupt:
            print(f'\nRun {self.id} goes on in Slurm: {self!r} follows it again, and its cancel() stops it.',
                  file=sys.stderr)
            raise

    def outputs(self) -> Json | None:
        """The workflow's output object, once the run COMPLETED; else None. Each File and Directory has its class,
        location, path and basename; on CWL, Toil adds size, checksum, nameroot, nameext and a Directory's listing."""
        return self.status().outputs

    def logs(self) -> str:
        """`leader.log`, the log of the whole run, Toil's or what Nextflow printed, so far: '' until Slurm has started
        the run's leader, and for good when it never does, as the local handle's is '' with no log.

        Raises:
            RequestRefused: As `status` raises it.
            ServiceUnavailable: The service could not be asked.
        """
        response = self._client.call('GET', f'/runs/{self.id}/logs/leader.log')
        # A 404 is its log alone, which Slurm makes as it starts the leader, while the run is there: the service deletes
        # a run some days after it ends, which `status` raises.
        if response.status_code == 404:
            self.status()
            return ''
        if not response.ok:
            self._client.answer(response)
        return response.content.decode('utf-8', errors='replace')

    def cancel(self) -> bool:
        """Cancel the run, and every job of it in Slurm's queue, and return once it has ended, as `wait(PATIENCE)`
        does: the service records the cancel and asks Slurm for it before it answers, so it is sent once.

        Returns:
            bool: True when the run is CANCELLED, by this call or before it; False when it had ended COMPLETED or
            FAILED, which it stays. As `concurrent.futures.Future.cancel`.

        Raises:
            RequestRefused: The run is another account's: only the account that submitted it, or the service's own,
                may cancel it; or it is no longer there, as `status` raises it.
            TimeoutError: It had not ended within PATIENCE seconds; the cancel stays recorded, and the run goes on.
            ServiceUnavailable: The service could not be asked; sending the cancel again finishes it.
        """
        self._client.answer(self._client.call('POST', f'/runs/{self.id}/cancel'))
        return self.wait(PATIENCE).state is RunState.CANCELLED


def _show_warnings(run: Run) -> None:
    """Print each warning of `run`, where it cannot be missed."""
    for warning in run.warnings:
        print(f'WARNING from the compute service: {warning}', file=sys.stderr)


def _status(answer: Json) -> RunStatus:
    """A run's answer as a `RunStatus`; its fields Sophios does not know are left out, and no message is parsed.
    Each File and Directory a Nextflow run published, its class and path, gains its location and basename, its
    copy's name, from the answer alone, so a run attached to later reads the same."""
    steps = tuple(StepStatus(_step_name(entry), RunState(entry['state'])) for entry in answer.get('steps') or ())
    outputs = answer.get('outputs')
    return RunStatus(RunState(answer['state']), answer.get('reason'), _time(answer.get('startedAt')),
                     _time(answer.get('endedAt')), steps,
                     None if outputs is None else {name: cwl_objects(value) for name, value in outputs.items()})


def _step_name(entry: Json) -> str:
    return str(entry.get('name') or f'(Slurm job {entry.get("slurmJobId")})')


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _json(response: requests.Response) -> Any:
    """The body of `response`, or None when it is not JSON: the one place an answer is parsed."""
    try:
        return response.json()
    except ValueError:
        return None


def _problems(response: requests.Response) -> list[Json]:
    """The problems an error answer lists, or one holding its text when it is not the contract's shape."""
    with contextlib.suppress(KeyError, TypeError):
        problems = _json(response)['errors']
        if isinstance(problems, list) and all(isinstance(problem, dict) for problem in problems):
            return problems
    return [{'message': response.text[:500]}]


def _said(response: requests.Response) -> str:
    return '; '.join(str(problem.get('message')) for problem in _problems(response))


def _line(warning: Any) -> str:
    if isinstance(warning, dict):
        return f'{request_field(warning["pointer"])}: {warning.get("message")}' if warning.get('pointer') \
            else str(warning.get('message'))
    return str(warning)
