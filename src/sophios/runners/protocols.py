"""Runner execution policy (`RunPolicy`) and capability audit (`require`)."""
from dataclasses import dataclass
from typing import Literal

from sophios import diagnostics

__all__ = ["AfterFailure", "RunPolicy", "require"]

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


def require(policy: RunPolicy, runner_name: str) -> tuple[diagnostics.Diagnostic, ...]:
    """Check whether `runner_name` (`'cwltool'`, `'toil-cwl-runner'`, `'nextflow'`) satisfies `policy`."""
    diags: list[diagnostics.Diagnostic] = []
    if runner_name == "cwltool":
        if policy.retries is not None and policy.retries > 0:
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E403,
                    "cwltool does not support `RunPolicy(retries=...)`",
                    fix="Run with `Toil()` or `Nextflow()`, or omit `retries`.",
                )
            )
        if policy.max_parallel is not None:
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E403,
                    "cwltool does not support `RunPolicy(max_parallel=...)`",
                    fix="Run with `Toil()` or `Nextflow()`, or omit `max_parallel`.",
                )
            )
        if policy.after_failure == "stop":
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E403,
                    "cwltool does not support `RunPolicy(after_failure='stop')`",
                    fix="Run with `Nextflow()`, or use `after_failure='finish_running'`.",
                )
            )
    elif runner_name == "toil-cwl-runner":
        if policy.after_failure == "stop":
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E403,
                    "toil-cwl-runner does not support `RunPolicy(after_failure='stop')`",
                    fix="Run with `Nextflow()`, or omit `after_failure`.",
                )
            )
    return tuple(diags)
