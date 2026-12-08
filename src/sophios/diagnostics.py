"""Stage-indexed diagnostics shared across Sophios surfaces, doors, runners, and CLI.

Pure Python standard library leaf: imports nothing from Sophios so every layer
can emit structured E1xx-E5xx diagnostics without depending on kernel internals.
"""
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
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
    """Line/column span in a source file."""

    path: str
    line: int
    col: int
    end_line: int | None = None
    end_col: int | None = None

    def to_dict(self) -> dict[str, str | int]:
        """Serialize span to a JSON-compatible dict."""
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class Locator:
    """Logical workflow/step/port location for a diagnostic."""

    workflow: str
    step_id: str | None = None
    port: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Serialize locator to a JSON-compatible dict."""
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Structured diagnostic emitted at any stage (E1xx-E5xx)."""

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


class SophiosError(Exception):
    """Structured exception carrying one or more stage-indexed Diagnostics."""

    diagnostics: tuple[Diagnostic, ...]

    def __init__(self, diagnostics_in: Diagnostic | Iterable[Diagnostic]) -> None:
        if isinstance(diagnostics_in, Diagnostic):
            items: tuple[Diagnostic, ...] = (diagnostics_in,)
        else:
            items = tuple(diagnostics_in)
        if not items:
            raise ValueError("SophiosError requires at least one Diagnostic")
        self.diagnostics = items
        summary = "\n".join(f"[{d.code}] {d.message}" for d in items)
        super().__init__(summary)

    @property
    def diagnostic(self) -> Diagnostic:
        """Primary diagnostic (first entry in `self.diagnostics`)."""
        return self.diagnostics[0]
