"""Authoring specs, port tables, tool output captures, and runtime placeholders for `sophios.api.python`."""
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any as TypingAny, Literal

from ruamel.yaml import YAML

from sophios import diagnostics, runners
from sophios.kernel import abt, types as ktypes
from sophios.surface import lift, schema, syntax, wic
from .types import (
    Enum,
    TypeLike,
    _InputExpr,
    _JoinArg,
    _RuntimeHole,
    _SymExpr,
    _TypeSpec,
    _fail,
    _render_join_part,
    as_type_spec,
)

__all__ = [
    "Inputs",
    "Needs",
    "Outputs",
    "Runtime",
    "Stage",
    "StageText",
    "glob",
    "path",
    "read",
    "stderr",
    "stdout",
]


class Runtime:
    """Task-only `{runtime.cores}` and `{runtime.memory}` command placeholders."""

    cores = _RuntimeHole("cores")
    memory = _RuntimeHole("memory")


def _is_type_like(raw: object) -> bool:
    return isinstance(raw, _TypeSpec) or (isinstance(raw, type) and issubclass(raw, Enum) and raw is not Enum)


def _split_type_tail(
    parts: tuple[object, ...], typ: TypeLike | None, fn_name: str
) -> tuple[tuple[object, ...], _TypeSpec | None]:
    if parts and _is_type_like(parts[-1]):
        if typ is not None:
            _fail(
                diagnostics.Code.E102,
                f"`{fn_name}` received output type both positionally and via `typ=`",
                "Pass the output type once.",
            )
        return parts[:-1], as_type_spec(parts[-1])
    return parts, (as_type_spec(typ) if typ is not None else None)


def _render_capture_template(parts: tuple[object, ...], fn_name: str, example: str) -> str:
    if not parts:
        _fail(diagnostics.Code.E102, f"`{fn_name}` requires a non-empty path/pattern", f"Pass e.g. `{example}`.")
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
        elif isinstance(part, _InputExpr):
            chunks.append(f"{{{part._ref_name}}}")
        else:
            _fail(
                diagnostics.Code.E102,
                f"`{fn_name}` parts must be strings or Tool input handles, got {part!r}",
                f"Pass e.g. `{example}`.",
            )
    rendered = "".join(chunks)
    if not rendered:
        _fail(diagnostics.Code.E102, f"`{fn_name}` requires a non-empty path/pattern", f"Pass e.g. `{example}`.")
    return rendered


def _make_sink(template: str) -> _JoinArg:
    """Build a `_JoinArg` command/args/env sink token from the same parsed template as the capture."""
    atoms, diags = syntax.parse_str_template(template)
    if diags or atoms is None:
        raise diagnostics.SophiosError(diags)
    src_parts: list[str] = []
    env_parts: list[str] = []
    for atom in atoms:
        if isinstance(atom, abt.PortRef):
            hole = f"{{{atom.port}.{atom.field}}}" if atom.field else f"{{{atom.port}}}"
            src_parts.append(hole)
            env_parts.append(hole)
        else:
            src_parts.append(_render_join_part(atom, quote=True))
            env_parts.append(_render_join_part(atom, quote=False))
    return _JoinArg("".join(src_parts), "".join(env_parts))


@dataclass(frozen=True, slots=True)
class _Capture:
    """Typed output capture specification passed directly into `Outputs(...)` for a `Tool`."""

    typ: ktypes.Type
    source: str
    stream_kind: str | None = None
    stream_file: str | None = None
    sink: _JoinArg | None = None

    def to_wic_decl(self) -> str:
        """Format as canonical 0.2.0 `out_decl` string."""
        return f"{wic.format_type(self.typ)} = {self.source}"


class _StreamCapture(_Capture):
    """Callable stream capture (`stdout` / `stderr`) usable bare or with a filename and optional `File(...)` type."""

    def __call__(
        self,
        *parts: str | _SymExpr | TypeLike,
        typ: TypeLike | None = None,
    ) -> _Capture:
        name_parts, spec = _split_type_tail(parts, typ, self.source)
        out_spec = spec if spec is not None else _TypeSpec(ktypes.FileT())
        if out_spec.default is not None:
            _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from output type.")
        if not isinstance(out_spec.typ, ktypes.FileT):
            _fail(
                diagnostics.Code.E203,
                f"`{self.source}` captures a File, got {wic.format_type(out_spec.typ)}",
                f"Pass a `File(...)` type or use `read({self.source})` for data values.",
            )
        filename = (
            _render_capture_template(name_parts, self.source, f"{self.source}('out.txt')") if name_parts else None
        )
        return _Capture(out_spec.typ, self.source, self.source, filename)


stdout = _StreamCapture(ktypes.FileT(), "stdout", "stdout", None)
stderr = _StreamCapture(ktypes.FileT(), "stderr", "stderr", None)


def glob(
    *parts: str | _SymExpr | TypeLike,
    typ: TypeLike | None = None,
) -> _Capture:
    """Capture output file(s) in the task workdir matching a glob pattern with an explicit type.

    Matches are sorted deterministically in Unicode code-point order. Pass the expected
    output type (`List(File)`, `File`, or `Opt(File)`) as the last positional argument
    or via `typ=` so single vs. optional vs. list cardinality is always explicit.

    Args:
        *parts: One or more literal strings or `Tool` input port handles concatenated
            into a relative glob pattern, optionally followed by the output type.
        typ: Explicit output type specification (`List(File)`, `File`, `Opt(File)`, etc.).

    Returns:
        A typed capture for `Outputs(port=glob('*.bam', List(File)))`.

    Raises:
        SophiosError: With `E102` if the pattern is empty or the output type is missing
            or declares `default=`.
    """
    pattern_parts, spec = _split_type_tail(parts, typ, "glob")
    if spec is None:
        _fail(
            diagnostics.Code.E102,
            "`glob` requires an explicit output type (`List(File)`, `File`, or `Opt(File)`)",
            "Pass e.g. `glob('*.bam', List(File))` or `glob('*.bam', File)`.",
        )
    if spec.default is not None:
        _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from output type.")
    pattern = _render_capture_template(pattern_parts, "glob", "glob('*.bam', List(File))")
    return _Capture(spec.typ, f"glob({syntax.format_quoted(pattern)})")


def path(
    *parts: str | _SymExpr | TypeLike,
    typ: TypeLike | None = None,
) -> _Capture:
    """Capture an exact file or directory inside the task working directory.

    Defaults to `File`; pass `Dir` or `File(...)` as the last positional argument or
    via `typ=` when capturing a directory or typed file.

    Args:
        *parts: One or more literal strings or `Tool` input port handles concatenated
            into a relative path (for example `path(inp.out_dir, Dir)` or
            `path(inp.reads.nameroot, '.bam')`), optionally followed by the output type.
        typ: Optional output type specification (defaults to `File`).

    Returns:
        A typed capture for `Outputs(port=path('counts.tsv'))`.

    Raises:
        SophiosError: With `E102` if the path is empty or `typ` declares `default=`.
    """
    name_parts, spec = _split_type_tail(parts, typ, "path")
    out_spec = spec if spec is not None else _TypeSpec(ktypes.FileT())
    if out_spec.default is not None:
        _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from output type.")
    rel = _render_capture_template(name_parts, "path", "path('cfg.json')")
    return _Capture(out_spec.typ, f"path({syntax.format_quoted(rel)})", sink=_make_sink(rel))


def read(
    *parts: str | _SymExpr | _Capture | TypeLike,
    typ: TypeLike | None = None,
) -> _Capture:
    """Read a UTF-8 value (<= 64 KiB) from `stdout`, `stderr`, or a relative file path.

    Defaults to `String` (raw UTF-8 text). Pass any non-path type (`Int`, `Float`,
    `Bool`, `List(...)`, `Map(...)`, `Record(...)`, `Opt(...)`, `Enum`, `Sum(...)`)
    as the last positional argument or via `typ=` to strictly JSON-decode the text.

    Args:
        *parts: Either `stdout`, `stderr`, a `stdout('file.txt')`/`stderr(...)`
            capture, or literal strings / `Tool` input port handles naming a relative
            file in the task workdir, optionally followed by the output type.
        typ: Optional non-path output type specification (defaults to `String`).

    Returns:
        A typed capture for `Outputs(port=read(stdout))` or `Outputs(n=read(stdout, Int))`.

    Raises:
        SophiosError: With `E102` if the source is empty/invalid or `default=` is set,
            or `E203` if `typ` contains `File` or `Dir`.
    """
    src_parts, spec = _split_type_tail(parts, typ, "read")
    out_spec = spec if spec is not None else _TypeSpec(ktypes.STRING)
    if out_spec.default is not None:
        _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from output type.")
    if ktypes.contains_path(out_spec.typ):
        _fail(
            diagnostics.Code.E203,
            f"`read(...)` cannot capture File or Dir, got {wic.format_type(out_spec.typ)}",
            "Use `path(...)`, `glob(...)`, `stdout`, or `stderr` for File/Dir outputs.",
        )
    if len(src_parts) == 1 and isinstance(src_parts[0], _Capture) and src_parts[0].source in ("stdout", "stderr"):
        cap = src_parts[0]
        return _Capture(out_spec.typ, f"read({cap.source})", cap.stream_kind, cap.stream_file)
    rel = _render_capture_template(src_parts, "read", "read(stdout)")
    return _Capture(out_spec.typ, f"read({syntax.format_quoted(rel)})", sink=_make_sink(rel))


class Inputs:
    """Named input port schema exposing typed attribute handles (for example `inp.reads`).

    Used both for `Tool(..., inputs=Inputs(...))` and `Workflow(..., inputs=Inputs(...))`.
    Accessing `inp.<name>` returns a typed symbolic handle that validates attribute
    access, predicates, and port bindings before compilation.
    """

    def __init__(self, /, **ports: TypeLike) -> None:
        """Declare named input ports.

        Args:
            **ports: Mapping from valid port identifiers to type specifications
                (such as `File`, `String(default='hi')`, `Opt(Int)`, or an `Enum` subclass).

        Raises:
            SophiosError: With `E102` if any port name is invalid or reserved.
            TypeError: If any port value is not a valid `sophios.api.python.types` spec.
        """
        specs: dict[str, _TypeSpec] = {}
        handles: dict[str, _InputExpr] = {}
        for name, raw in ports.items():
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_PORT_NAMES:
                _fail(diagnostics.Code.E102, f"Invalid input port name {name!r}", "Use a non-reserved identifier.")
            sp = as_type_spec(raw)
            specs[name] = sp
            handles[name] = _InputExpr(sp.typ, name, ((name, sp),))
        self._specs = specs
        self._handles = handles

    def __getitem__(self, name: str) -> _InputExpr:
        if name in self._handles:
            return self._handles[name]
        raise KeyError(f"Unknown input port {name!r}")

    def __getattr__(self, name: str) -> _InputExpr:
        if name in self._handles:
            return self._handles[name]
        raise AttributeError(f"Unknown input port {name!r}")

    @classmethod
    def of(cls, /, **values: TypingAny) -> runners.InputValues:
        """Build typed runtime workflow input values for `Workflow.run`, `sites`, or `compute`.

        Args:
            **values: Mapping from valid input port identifiers to runtime Python values.

        Returns:
            An immutable `InputValues` object.
        """
        for name in values:
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_PORT_NAMES:
                _fail(diagnostics.Code.E102, f"Invalid input port name {name!r}", "Use a non-reserved identifier.")
        return runners.InputValues(values=dict(values))

    @classmethod
    def load(cls, path: Path | str) -> runners.InputValues:
        """Load runtime workflow inputs from a YAML or JSON job file.

        Accepts both Sophios values (`data: input.txt`) and CWL job objects
        (`data: {class: File, path: input.txt}`) on every target. Local runs
        resolve relative paths against the file's directory (overridden by
        `RunConfig.relative_to`); remote sites and compute resolve them against
        `RunConfig.relative_to`.

        Args:
            path: Filesystem path to a YAML or JSON mapping file.

        Returns:
            An immutable `InputValues` referencing `path` and its parsed mapping.

        Raises:
            FileNotFoundError: If `path` does not exist.
            ValueError: If the file does not contain a top-level mapping.
        """
        src = Path(path)
        raw = YAML(typ="safe").load(src.read_text(encoding="utf-8"))
        if raw is None:
            parsed: dict[str, TypingAny] = {}
        elif isinstance(raw, Mapping):
            parsed = dict(raw)
        else:
            raise ValueError(f"Input file {str(src)!r} must contain a YAML/JSON mapping, got {type(raw).__name__}")
        return runners.InputValues(values=parsed, source_file=src)


def inputs_wic_dict(inputs: Inputs) -> dict[str, str]:
    """Serialize `inputs` to a canonical 0.2.0 `inputs:` mapping."""
    return {
        name: lift.format_port_decl(abt.PortDecl(name, sp.typ, sp.default))
        for name, sp in inputs._specs.items()
    }


class Outputs:
    """Named output port table for a `Tool` or `Workflow`.

    Pass output captures (`stdout`, `stderr`, `path(...)`, `glob(...)`, `read(...)`)
    when declaring a `Tool`, or step output handles / constants when declaring a `Workflow`.
    """

    def __init__(self, /, **outputs: TypingAny) -> None:
        """Declare named output ports.

        Args:
            **outputs: Mapping from valid output identifiers to capture specs (for `Tool`)
                or step output handles / typed constants (for `Workflow`).

        Raises:
            SophiosError: With `E102` if any output name is invalid or reserved.
        """
        for name in outputs:
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
                _fail(diagnostics.Code.E102, f"Invalid output port name {name!r}", "Use a non-reserved identifier.")
        self._items: dict[str, TypingAny] = dict(outputs)

    def __getitem__(self, name: str) -> TypingAny:
        if name not in self._items:
            raise KeyError(f"Unknown output port {name!r}")
        val = self._items[name]
        match val:
            case _Capture(sink=None):
                _fail(
                    diagnostics.Code.E102,
                    f"Output port {name!r} has no sink path ({val.source})",
                    "Only `path(...)` and `read('<file>')` outputs can be used as command/args sinks.",
                )
            case _Capture(sink=sink):
                return sink
            case _:
                return val

    def __getattr__(self, name: str) -> TypingAny:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._items:
            return self[name]
        raise AttributeError(f"Unknown output port {name!r}")


@dataclass(frozen=True, slots=True)
class Needs:
    """Hardware and scheduler resource requirements for a `Tool`.

    Environment variables are declared separately via `Tool(..., env=...)`.

    Attributes:
        cores: Minimum CPU cores (`>= 1`).
        memory: RAM quantity string (for example `'4 GiB'` or `'512 MiB'`).
        disk: Scratch/output disk space quantity string (for example `'20 GiB'`).
        gpus: Number of GPUs requested (`>= 0`).
        time: Wall-clock limit string (for example `'30 m'`, `'2 h'`, or `'1 d'`).
        network: Whether the container requires outbound network access.
        gpu_runtime: Optional CUDA runtime minimum (for example `'12.6'`). Lowered on CWL;
            emits an informational `E303` note on Nextflow while still requesting `gpus`.
        gpu_capability: Optional GPU compute capability string (for example `'8.0'`).
            Lowered on CWL; emits an informational `E303` note on Nextflow.
    """

    cores: int | None = None
    memory: str | None = None
    disk: str | None = None
    gpus: int | None = None
    time: str | None = None
    network: bool | None = None
    gpu_runtime: str | None = None
    gpu_capability: str | None = None

    def __post_init__(self) -> None:
        if self.cores is not None and (isinstance(self.cores, bool) or self.cores < 1):
            _fail(diagnostics.Code.E102,
                  f"`cores` must be >= 1, got {self.cores!r}", "Pass a positive int for `cores`.")
        if self.gpus is not None and (isinstance(self.gpus, bool) or self.gpus < 0):
            _fail(diagnostics.Code.E102,
                  f"`gpus` must be >= 0, got {self.gpus!r}", "Pass a non-negative int for `gpus`.")
        quantities: tuple[tuple[str | None, Literal["bytes", "time"]], ...] = (
            (self.memory, "bytes"),
            (self.disk, "bytes"),
            (self.time, "time"),
        )
        for field_val, unit in quantities:
            if field_val is not None:
                _, ds = syntax.parse_quantity(field_val, unit)
                if ds:
                    raise diagnostics.SophiosError(ds[0])
        if self.network is not None and not isinstance(self.network, bool):
            _fail(diagnostics.Code.E102, "`network` must be a bool", "Pass `True` or `False` for `network`.")
        for name, value in (("gpu_runtime", self.gpu_runtime), ("gpu_capability", self.gpu_capability)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                _fail(
                    diagnostics.Code.E102,
                    f"`{name}` must be a non-blank string, got {value!r}",
                    f"Omit `{name}` or pass a non-blank string.",
                )


def needs_wic_dict(needs: Needs) -> schema.NeedsDict:
    """Serialize `needs` to a 0.2.0 `NeedsDict`."""
    d: schema.NeedsDict = {}
    if needs.cores is not None:
        d["cores"] = needs.cores
    if needs.memory is not None:
        d["memory"] = needs.memory
    if needs.disk is not None:
        d["disk"] = needs.disk
    if needs.gpus is not None:
        d["gpus"] = needs.gpus
    if needs.time is not None:
        d["time"] = needs.time
    if needs.network is not None:
        d["network"] = needs.network
    if needs.gpu_runtime is not None:
        d["gpu_runtime"] = needs.gpu_runtime
    if needs.gpu_capability is not None:
        d["gpu_capability"] = needs.gpu_capability
    return d


@dataclass(frozen=True, slots=True)
class Stage:
    """Stage an input `File` or `Dir` port into a chosen path in the task workdir.

    Attributes:
        port: Top-level `Tool` input port handle (`inp.<port>`).
        as_path: Relative destination path inside the task working directory
            (may interpolate `{port}` references).
        writable: When `True`, stage a writable copy instead of a read-only mount.
    """

    port: _SymExpr
    as_path: str
    writable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.port, _InputExpr):
            _fail(diagnostics.Code.E102, "`Stage.port` must be a `Tool` input port handle", "Pass `inp.<port>`.")
        if "." in self.port._ref_name:
            _fail(diagnostics.Code.E102, "`Stage.port` must name a top-level input port", "Stage the port itself.")


@dataclass(frozen=True, slots=True)
class StageText:
    """Materialize a templated UTF-8 text file inside the task working directory.

    Attributes:
        text: File contents (may contain `{port}` template placeholders).
        as_path: Relative destination path inside the task working directory.
    """

    text: str
    as_path: str


@dataclass(frozen=True, slots=True)
class StageData:
    """Materialize a pure-data input port into a file inside the task working directory.

    Attributes:
        port: Top-level `Tool` input port handle (`inp.<port>`) of a non-path type.
        as_path: Relative destination path inside the task working directory.
    """

    port: _SymExpr
    as_path: str

    def __post_init__(self) -> None:
        match self.port:
            case _InputExpr() if "." not in self.port._ref_name:
                return
            case _InputExpr():
                _fail(diagnostics.Code.E102, "`StageData.port` must name a top-level input port", "Stage the port itself.")
            case _:
                _fail(diagnostics.Code.E102, "`StageData.port` must be a `Tool` input port handle", "Pass `inp.<port>`.")


def stage_wic_dict(item: Stage | StageText | StageData) -> schema.StageDict:
    """Serialize a `Stage`, `StageText`, or `StageData` item to its 0.2.0 schema dict."""
    match item:
        case Stage(port, as_path, writable):
            d: schema.StageInputDict = {"input": port._ref_name, "as": as_path}
            if writable:
                d["writable"] = True
            return d
        case StageText(text, as_path):
            return {"text": text, "as": as_path}
        case StageData(port, as_path):
            return {"data": port._ref_name, "as": as_path}
