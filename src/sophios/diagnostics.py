"""Stage-indexed diagnostics shared across Sophios surfaces, doors, runners, and CLI.

Pure Python standard library leaf: imports nothing from Sophios so every layer
can emit structured E1xx-E5xx diagnostics without depending on kernel internals.
"""
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
import json
import sys
from typing import Self


class Severity(StrEnum):
    """Diagnostic severity: hard error or informational note."""

    ERROR = "error"
    NOTE = "note"


class DiagnosticKind(StrEnum):
    """Compiler/execution stage derived deterministically from the first digit of Code."""

    SYNTAX = "syntax"
    STATIC = "static"
    TARGET = "target"
    PREFLIGHT = "preflight"
    RUN = "run"


class Code(StrEnum):
    """23 contiguous stage-indexed diagnostic codes (E1xx-E5xx) with stable slugs."""

    slug: str

    def __new__(cls, value: str, slug: str) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.slug = slug
        return member

    E101 = ("E101", "bad_yaml")
    E102 = ("E102", "bad_syntax")
    E103 = ("E103", "bad_foreign_tool")
    E104 = ("E104", "missing_file")
    E201 = ("E201", "unbound_name")
    E202 = ("E202", "duplicate_name")
    E203 = ("E203", "type_mismatch")
    E204 = ("E204", "missing_input")
    E205 = ("E205", "non_exhaustive")
    E206 = ("E206", "bad_predicate")
    E207 = ("E207", "version_direction")
    E208 = ("E208", "inferred_edge")
    E301 = ("E301", "opaque_foreign")
    E302 = ("E302", "reserved_feature")
    E303 = ("E303", "target_limit")
    E401 = ("E401", "missing_path")
    E402 = ("E402", "runner_missing")
    E403 = ("E403", "policy_unmet")
    E404 = ("E404", "pair_unsupported")
    E501 = ("E501", "step_failed")
    E502 = ("E502", "runner_failed")
    E503 = ("E503", "service_error")
    E504 = ("E504", "eval_failed")


_STAGE_TO_KIND: dict[str, DiagnosticKind] = {
    "1": DiagnosticKind.SYNTAX,
    "2": DiagnosticKind.STATIC,
    "3": DiagnosticKind.TARGET,
    "4": DiagnosticKind.PREFLIGHT,
    "5": DiagnosticKind.RUN,
}

CODE_SLUGS: dict[Code, str] = {code: code.slug for code in Code}


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """Line and column span pointing into a source file.

    Attributes:
        path: File path or virtual source name (such as `'<string>'`).
        line: 1-based start line number.
        col: 1-based start column number.
        end_line: Optional 1-based inclusive end line number.
        end_col: Optional 1-based end column number.
    """

    path: str
    line: int
    col: int
    end_line: int | None = None
    end_col: int | None = None

    def to_dict(self) -> dict[str, str | int]:
        """Serialize non-null span fields to a JSON-compatible dictionary.

        Returns:
            Dictionary containing `path`, `line`, `col`, and optional `end_line`/`end_col`.
        """
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class Locator:
    """Logical workflow, step, and port location for a diagnostic.

    Attributes:
        workflow: Workflow name where the diagnostic originated.
        step_id: Optional step identifier within `workflow`.
        port: Optional input or output port name on `step_id`.
    """

    workflow: str
    step_id: str | None = None
    port: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Serialize non-null locator fields to a JSON-compatible dictionary.

        Returns:
            Dictionary containing `workflow` and optional `step_id`/`port`.
        """
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Structured diagnostic emitted at any compiler or runtime stage (`E1xx`–`E5xx`).

    Attributes:
        severity: `Severity.ERROR` (halting) or `Severity.NOTE` (informational).
        code: Stage-indexed `Code` (`E101`–`E504`).
        message: Human-readable description of the problem or note.
        fix: Actionable remediation text (required for `Severity.ERROR`).
        span: Optional source file line/column span.
        locator: Optional logical `(workflow, step_id, port)` locator.
        target: Optional target backend name (`'cwl'` or `'nextflow'`).
        upstream: Optional underlying error text from an external tool or runner.
    """

    severity: Severity
    code: Code
    message: str
    fix: str | None = None
    span: SourceSpan | None = None
    locator: Locator | None = None
    target: str | None = None
    upstream: str | None = None

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("Diagnostic.message must be non-empty")
        if self.severity is Severity.ERROR and (self.fix is None or not self.fix.strip()):
            raise ValueError(f"Diagnostic {self.code} with ERROR severity requires a non-empty fix")

    @property
    def kind(self) -> DiagnosticKind:
        """Stage kind derived from the first digit of code so mismatches are unrepresentable."""
        return _STAGE_TO_KIND[self.code[1]]

    @property
    def slug(self) -> str:
        """Stable machine-readable slug for this diagnostic code."""
        return self.code.slug

    def to_dict(self) -> dict[str, object]:
        """Serialize diagnostic to a JSON-compatible dict for `--diagnostics json`."""
        optional: dict[str, object | None] = {
            "fix": self.fix,
            "span": self.span.to_dict() if self.span is not None else None,
            "locator": self.locator.to_dict() if self.locator is not None else None,
            "target": self.target,
            "upstream": self.upstream,
        }
        base: dict[str, object] = {
            "severity": str(self.severity),
            "kind": str(self.kind),
            "code": str(self.code),
            "slug": self.slug,
            "message": self.message,
        }
        return base | {k: v for k, v in optional.items() if v is not None}

    def __str__(self) -> str:
        return format_diagnostic(self, "text")


_CODE_EXPLANATIONS: dict[Code, tuple[str, str]] = {
    Code.E101: ("Malformed YAML or invalid syntax token.", "Fix YAML syntax at the reported line and column."),
    Code.E102: ("Document violates `.wic` schema or reserved syntax.", "Check key names and value shapes against the schema."),
    Code.E103: ("Foreign `.cwl` or `.nf` document failed parsing or schema check.", "Fix syntax or schema errors in the foreign file."),
    Code.E104: ("Referenced workflow or tool file was not found.", "Check the file path or search directories."),
    Code.E201: ("Unbound port, step, or anchor reference.", "Declare the input or reference an earlier step output."),
    Code.E202: ("Duplicate step, binder, or tool identifier in the same scope.", "Give each step or binder a unique name."),
    Code.E203: ("Port binding or literal does not match the expected type.", "Provide a value or handle of a compatible type."),
    Code.E204: ("Required input port was omitted and could not be inferred.", "Bind the required input port explicitly."),
    Code.E205: ("`match` cases do not exhaustively cover every `Sum`/`Opt`/`Enum` arm.", "Add cases for every declared arm."),
    Code.E206: ("Invalid predicate expression or symbolic `bool()` check.", "Use `Bool`-typed predicates in `when` or `choose`."),
    Code.E207: ("Unsupported cross-version import direction.", "Import older dialects from newer workflows, not vice versa."),
    Code.E208: ("Ambiguous, duplicate-sink, or notable inferred edge.", "Bind the intended upstream step output explicitly."),
    Code.E301: ("Opaque foreign task cannot be lowered to a different target dialect.", "Compile to the native target or rewrite as a portable 0.2.0 tool."),
    Code.E302: ("Reserved kernel construct is not lowered on this target.", "Unroll bounded loops or use `each`, `match`, or `choose`."),
    Code.E303: ("Workflow exceeds a target representation or capability boundary.", "Adjust types, integer bounds, or target-specific constructs."),
    Code.E401: ("Local or remote input/output path is missing, unreadable, or unwritable.", "Verify file existence, type, and directory permissions."),
    Code.E402: ("Required runner executable, container engine, or image is unavailable.", "Install/start the runner or container engine and verify image tags."),
    Code.E403: ("Execution policy, Slurm placement, or real-time declaration is unmet.", "Adjust runner/Slurm settings or declaration parameters."),
    Code.E404: ("Unsupported `(target, runner)` pair or execution mode.", "Select a runner matching the target and workflow capabilities."),
    Code.E501: ("A workflow step exited non-zero or was terminated by a signal.", "Inspect the step log above for the failing command."),
    Code.E502: ("Workflow runner process failed or was cancelled.", "Inspect the runner log file for the failure cause."),
    Code.E503: ("Remote site or SSH transport call failed.", "Verify SSH connectivity, remote paths, and scheduler status."),
    Code.E504: ("Runtime dynamic evaluation check failed (`unbox` or bounds error).", "Ensure runtime data matches the expected `unbox` type and bounds."),
}


def explain_code(code: Code) -> tuple[str, str]:
    """Look up the standard meaning and default fix for a diagnostic code.

    Args:
        code: One of the 23 `Code` members (`E101`–`E504`).

    Returns:
        A `(meaning, default_fix)` tuple describing the code.
    """
    return _CODE_EXPLANATIONS[code]


def format_diagnostic(diag: Diagnostic, fmt: str = "text") -> str:
    """Format a diagnostic for human terminal output or JSON tooling.

    Args:
        diag: Diagnostic instance to render.
        fmt: Output format: `'text'` (default) or `'json'`.

    Returns:
        Single-line formatted string.
    """
    if fmt == "json":
        return json.dumps(diag.to_dict())
    prefix = f"{diag.span.path}:{diag.span.line}:{diag.span.col}: " if diag.span is not None else ""
    parts = [f"{prefix}{diag.severity} [{diag.code}]"]
    if diag.target:
        parts.append(f"({diag.target})")
    if diag.locator is not None:
        loc_bits = [bit for bit in (diag.locator.workflow, diag.locator.step_id, diag.locator.port) if bit]
        if loc_bits:
            parts.append(f"at {'.'.join(loc_bits)}:")
    parts.append(diag.message)
    if diag.upstream:
        parts.append(f"(upstream: {diag.upstream})")
    if diag.fix:
        parts.append(f"Fix: {diag.fix}")
    return " ".join(parts)


def report(diagnostics_in: Iterable[Diagnostic], fmt: str = "text") -> None:
    """Write formatted diagnostics line by line to `sys.stderr`.

    Args:
        diagnostics_in: Sequence or iterable of `Diagnostic` instances.
        fmt: Output format passed to `format_diagnostic` (`'text'` or `'json'`).
    """
    for diag in diagnostics_in:
        print(format_diagnostic(diag, fmt), file=sys.stderr)


class SophiosError(Exception):
    """Structured exception carrying one or more stage-indexed `Diagnostic` records.

    Attributes:
        diagnostics: Non-empty tuple of all diagnostics raised together.
    """

    diagnostics: tuple[Diagnostic, ...]

    def __init__(self, diagnostics_in: Diagnostic | Iterable[Diagnostic]) -> None:
        """Initialize a `SophiosError` from one or more diagnostics.

        Args:
            diagnostics_in: A single `Diagnostic` or non-empty iterable of diagnostics.

        Raises:
            ValueError: If `diagnostics_in` is empty.
        """
        if isinstance(diagnostics_in, Diagnostic):
            items: tuple[Diagnostic, ...] = (diagnostics_in,)
        else:
            items = tuple(diagnostics_in)
        if not items:
            raise ValueError("SophiosError requires at least one Diagnostic")
        self.diagnostics = items
        summary = "\n".join(format_diagnostic(d, "text") for d in items)
        super().__init__(summary)

    @classmethod
    def error(
        cls,
        code: Code,
        message: str,
        fix: str = "Check configuration, paths, and inputs.",
        *,
        span: SourceSpan | None = None,
        locator: Locator | None = None,
    ) -> Self:
        """Construct a `SophiosError` carrying a single `ERROR` diagnostic.

        Args:
            code: Diagnostic code (`E101`–`E504`).
            message: Human-readable error message.
            fix: Actionable fix suggestion.
            span: Optional source file span.
            locator: Optional `(workflow, step_id, port)` locator.

        Returns:
            A new `SophiosError` wrapping the constructed `Diagnostic`.
        """
        return cls(Diagnostic(Severity.ERROR, code, message, fix=fix, span=span, locator=locator))

    @property
    def diagnostic(self) -> Diagnostic:
        """Primary diagnostic (first entry in `self.diagnostics`)."""
        return self.diagnostics[0]
