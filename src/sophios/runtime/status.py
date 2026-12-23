"""How a run is, and how it ended: what `Workflow.start()`'s handle reports.

The states and the status are those the compute service reports for a run (its contract 3),
so a run reads the same wherever it runs. `WorkflowRunError` is what the handle's `collect()`
raises for a run that did not complete.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from ..diagnostics import Code, Diagnostic, Severity, SophiosError

type Json = dict[str, Any]


def _path_from_cwl_entry(entry: Mapping[str, Any]) -> Path:
    if isinstance(entry.get("path"), str):
        return Path(entry["path"])
    loc = entry.get("location")
    if isinstance(loc, str):
        return Path(url2pathname(urlparse(loc).path)) if loc.startswith("file://") else Path(loc)
    raise TypeError(f"Missing path/location in File/Directory object: {entry!r}")


def _decode_output_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        if value.get("class") in ("File", "Directory"):
            return _path_from_cwl_entry(value)
        return {k: _decode_output_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_output_value(item) for item in value]
    return value


class RunState(Enum):
    """Where a run is: the states the compute service reports, too.

    QUEUED and RUNNING may change; COMPLETED, FAILED and CANCELLED never do. A local
    run is never seen QUEUED: `Workflow.start()` returns once its runner has started,
    or could not be started.
    """

    QUEUED = 'QUEUED'
    RUNNING = 'RUNNING'
    COMPLETED = 'COMPLETED'
    FAILED = 'FAILED'
    CANCELLED = 'CANCELLED'


@dataclass(frozen=True, slots=True)
class RunResult:
    """A run that COMPLETED, and where it left its outputs and its log: what `RunHandle.collect()` returns."""

    #: COMPLETED: a run that ends any other way is raised, as `WorkflowRunError`.
    state: RunState
    #: The workflow's output object, or None when the runner gave none.
    outputs: Json | None
    #: The run's outputs folder: the one a CWL runner moved the workflow's outputs to, or the one the Nextflow pipeline
    #: copied them into.
    outdir: Path
    #: Both of the runner's streams, as they came: `<basepath>/run_<workflow>.log`.
    log_file: Path
    #: The runner's exit code, 0.
    exit_code: int
    #: The notes compiling and preparing the run made: what was printed on stderr before it started.
    diagnostics: tuple[Diagnostic, ...] = ()

    def output_value(self, name: str) -> Any:
        """Return output port `name` with File/Directory objects decoded to `Path`."""
        if self.outputs is None or name not in self.outputs:
            raise KeyError(name)
        return _decode_output_value(self.outputs[name])


@dataclass(frozen=True, slots=True)
class StepStatus:
    """A step of the run that failed: how it ended, by exit status or by signal, when the runner said."""

    name: str
    state: RunState
    exit_status: int | None = None
    signal: str | None = None


@dataclass(frozen=True, slots=True)
class RunStatus:
    """A run's status: where it is, and how it ended once it has."""

    #: Where the run is.
    state: RunState
    #: Why it is in its state, when there is something to say.
    reason: str | None = None
    #: When the runner started; None until then.
    started_at: datetime | None = None
    #: When the run ended; None until then.
    ended_at: datetime | None = None
    #: The steps that failed, in the order they failed.
    steps: tuple[StepStatus, ...] = ()
    #: The workflow's output object, once the run COMPLETED.
    outputs: Json | None = None
    #: The runner's exit code, once it exited.
    exit_code: int | None = None


class WorkflowRunError(SophiosError):
    """A local run that did not complete: it FAILED, or was CANCELLED.

    Raised by `RunHandle.collect()`, and so by `Workflow.run()`, instead of returning,
    so a caller cannot miss a failed run. `exit_code` is the runner's, and `reason` the
    run status's: how the run ended. The lines printed before this error say why.
    """

    def __init__(
        self,
        workflow_name: str,
        exit_code: int,
        reason: str,
        steps: tuple[StepStatus, ...] = (),
        log_file: Path | None = None,
    ) -> None:
        self.code = Code.E501 if steps else Code.E502
        fix = (
            f"Inspect the runner log at {log_file} for details."
            if log_file is not None
            else "Inspect the runner log lines printed above for details."
        )
        super().__init__(
            Diagnostic(Severity.ERROR, self.code, message, fix=fix)
            for message in (
                f"workflow {workflow_name!r} did not complete: {reason}",
                "the lines printed above this error say why",
            )
        )
        self.workflow_name = workflow_name
        self.exit_code = exit_code
        self.reason = reason
        self.steps = steps
        self.log_file = log_file

    def __reduce__(self) -> tuple[Any, ...]:
        # The message is built from the arguments, so they, not `args`, are what a
        # copy or a trip between processes has to be rebuilt from.
        return type(self), (self.workflow_name, self.exit_code, self.reason, self.steps, self.log_file)
