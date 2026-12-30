"""Runner execution policy (`RunPolicy`) and what each runner is given for it (`answer_policy`)."""
from dataclasses import dataclass
from typing import Literal

from sophios import diagnostics

__all__ = ["AfterFailure", "PolicyAnswer", "RunPolicy", "answer_policy"]

type AfterFailure = Literal["stop", "finish_running"]


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """Target-neutral execution policy checked against the selected `Runner` before execution."""

    retries: int | None = None
    max_parallel: int | None = None
    after_failure: AfterFailure | None = None

    def __post_init__(self) -> None:
        if self.retries is not None and (isinstance(self.retries, bool) or self.retries < 0):
            raise ValueError(f"RunPolicy.retries must be >= 0, got {self.retries!r}")
        if self.max_parallel is not None and (isinstance(self.max_parallel, bool) or self.max_parallel < 1):
            raise ValueError(f"RunPolicy.max_parallel must be >= 1, got {self.max_parallel!r}")
        if self.after_failure is not None and self.after_failure not in ("stop", "finish_running"):
            raise ValueError(f"RunPolicy.after_failure must be 'stop' or 'finish_running', got {self.after_failure!r}")


@dataclass(frozen=True, slots=True)
class PolicyAnswer:
    """What a runner is given for a `RunPolicy`: arguments before its documents, and lines of `nextflow.config`."""

    flags: tuple[str, ...] = ()
    config: tuple[str, ...] = ()


def _refused(runner_name: str, setting: str, fix: str) -> diagnostics.Diagnostic:
    return diagnostics.Diagnostic(
        diagnostics.Severity.ERROR,
        diagnostics.Code.E403,
        f"{runner_name} does not support `RunPolicy({setting})`",
        fix=fix,
    )


def _nextflow_error_strategy(policy: RunPolicy, *, keep_going: bool = False) -> str | None:
    """Nextflow's `process.errorStrategy` for `policy` and `keep_going`, or None for neither."""
    after = "'ignore'" if keep_going else None
    if after is None:
        if policy.after_failure == "finish_running":
            after = "'finish'"
        elif policy.after_failure == "stop":
            after = "'terminate'"
    if policy.retries is not None and after is not None:
        return f"{{ task.attempt <= {policy.retries} ? 'retry' : {after} }}"
    if policy.retries is not None:
        return "'retry'"
    return after


def answer_policy(policy: RunPolicy, runner_name: str, *, keep_going: bool = False) -> PolicyAnswer:
    """What `runner_name` (`'cwltool'`, `'toil-cwl-runner'`, `'nextflow'`) is given for each setting of `policy`.

    Raises:
        SophiosError: E403 for each setting the runner cannot honour.
    """
    refusals: list[diagnostics.Diagnostic] = []
    flags: list[str] = []
    config: list[str] = []
    if runner_name == "cwltool":
        if policy.retries is not None and policy.retries > 0:
            refusals.append(
                _refused(runner_name, "retries=...", "Run with `Toil()` or `Nextflow()`, or omit `retries`.")
            )
        if policy.max_parallel is not None:
            refusals.append(
                _refused(runner_name, "max_parallel=...", "Run with `Toil()` or `Nextflow()`, or omit `max_parallel`.")
            )
        if policy.after_failure == "stop":
            refusals.append(
                _refused(runner_name, "after_failure='stop'", "Run with `Nextflow()`, or use 'finish_running'.")
            )
    elif runner_name == "toil-cwl-runner":
        if policy.retries is not None:
            flags.extend(["--retryCount", str(policy.retries)])
        if policy.max_parallel is not None:
            flags.extend(["--maxJobs", str(policy.max_parallel)])
        if policy.after_failure == "stop":
            refusals.append(
                _refused(runner_name, "after_failure='stop'", "Run with `Nextflow()`, or use 'finish_running'.")
            )
    elif runner_name == "nextflow":
        if policy.max_parallel is not None:
            flags.extend(["-qs", str(policy.max_parallel)])
        if policy.retries is not None:
            config.append(f"process.maxRetries = {policy.retries}")
        if keep_going and policy.after_failure == "stop":
            refusals.append(
                _refused(
                    runner_name,
                    "after_failure='stop'",
                    "Omit `after_failure='stop'` when `keep_going=True` (or use `after_failure='finish_running'`).",
                )
            )
        strategy = _nextflow_error_strategy(policy, keep_going=keep_going)
        if strategy is not None:
            config.append(f"process.errorStrategy = {strategy}")
        if keep_going:
            config.append("workflow.failOnIgnore = true")
    else:
        raise ValueError(f"no runner is called {runner_name!r}")
    if refusals:
        raise diagnostics.SophiosError(refusals)
    return PolicyAnswer(tuple(flags), tuple(config))
