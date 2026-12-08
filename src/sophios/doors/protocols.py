"""Door protocols and target result types (imports only kernel and diagnostics)."""
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol
from urllib.parse import urlparse
from urllib.request import url2pathname

from sophios import diagnostics
from sophios.kernel import abt, types

__all__ = [
    "Artifact",
    "Backdoor",
    "Importer",
    "LoadedTarget",
    "Lowered",
    "Refused",
    "TargetReport",
    "file_uri_to_path",
    "sanitize_ident",
]


def file_uri_to_path(raw: str) -> str:
    """Convert a `file://` URI into a local OS path (handling Windows drive letters and `%XX`); pass non-URIs through."""
    if raw.startswith("file://"):
        return url2pathname(urlparse(raw).path)
    return raw


def sanitize_ident(raw: str) -> str:
    """Convert an arbitrary file stem into a valid 0.2.0 identifier (`[A-Za-z_][A-Za-z0-9_]*`)."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if cleaned in {"true", "false", "null", "and", "or", "not"}:
        cleaned = f"{cleaned}_step"
    return cleaned


@dataclass(frozen=True, slots=True)
class LoadedTarget:
    """Imported tool or workflow handle satisfying `surface.python_api.CallableTarget`."""

    name: str
    ref: str
    kernel: abt.Task | abt.Workflow

    def to_kernel(self) -> abt.Task | abt.Workflow:
        """Return the underlying Kernel Task or Workflow."""
        return self.kernel


@dataclass(frozen=True, slots=True)
class Artifact:
    """Target output bundle mapping relative filenames to UTF-8 text contents."""

    target: str
    root_file: str
    files: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Lowered:
    """Successful Stage-3 back-door lowering."""

    artifact: Artifact


@dataclass(frozen=True, slots=True)
class Refused:
    """Failed Stage-3 back-door capability or lowering check."""

    diagnostics: tuple[diagnostics.Diagnostic, ...]


type TargetReport = Lowered | Refused


class Importer(Protocol):
    """Foreign language front door importing a file into Kernel `Task` or `Workflow`."""

    dialect: str

    def load(
        self, path: Path, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Import `path` into a Kernel `Task` or `Workflow`, or return Stage-1 diagnostics."""


class Backdoor(Protocol):
    """Target back door checking injectivity and lowering Kernel `Workflow` to standard target files."""

    target: str

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Verify representation injectivity for `typ` on this target."""

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Lower a statically checked Kernel `Workflow` into standard target files or Stage-3 diagnostics."""
