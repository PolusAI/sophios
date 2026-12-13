"""Authoring specs, port tables, tool output captures, and runtime placeholders for `sophios.api.python`."""
from dataclasses import dataclass
from typing import Any as TypingAny

from sophios import diagnostics
from sophios.kernel import abt, types as ktypes
from sophios.surface import lift, schema, syntax, wic
from .types import (
    Enum,
    TypeLike,
    _RuntimeHole,
    _SymExpr,
    _TypeSpec,
    _fail,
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
    "stderr",
    "stdout",
    "text",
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
        elif isinstance(part, _SymExpr) and part.is_input_port and part.ref_name is not None:
            chunks.append(f"{{{part.ref_name}}}")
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


@dataclass(frozen=True, slots=True)
class _Capture:
    """Typed output capture specification passed directly into `Outputs(...)` for a `Tool`."""

    typ: ktypes.Type
    source: str
    stream_kind: str | None = None
    stream_file: str | None = None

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
                f"Pass a `File(...)` type or use `text({self.source})` for `String`.",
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
    return _Capture(out_spec.typ, f"path({syntax.format_quoted(rel)})")


def text(*parts: str | _SymExpr | _Capture) -> _Capture:
    """Read UTF-8 text from `stdout`, `stderr`, or a relative file path into a `String` output.

    Args:
        *parts: Either `stdout`, `stderr`, a `stdout('file.txt')`/`stderr(...)`
            capture, or one or more literal strings / `Tool` input port handles naming a
            relative file in the task workdir.

    Returns:
        A typed `String` capture for `Outputs(port=text(stdout))`.

    Raises:
        SophiosError: With `E102` if the source is empty or invalid.
    """
    if len(parts) == 1 and isinstance(parts[0], _Capture) and parts[0].source in ("stdout", "stderr"):
        cap = parts[0]
        return _Capture(ktypes.STRING, f"text({cap.source})", cap.stream_kind, cap.stream_file)
    rel = _render_capture_template(parts, "text", "text(stdout)")
    return _Capture(ktypes.STRING, f"text({syntax.format_quoted(rel)})")


class Inputs:
    """Named input port schema exposing typed attribute handles (for example `inp.reads`).

    Used both for `Tool(..., inputs=Inputs(...))` and `Workflow(..., inputs=Inputs(...))`.
    Accessing `inp.<name>` returns a typed symbolic handle that validates attribute
    access, predicates, and port bindings before compilation.
    """

    def __init__(self, **ports: TypeLike) -> None:
        """Declare named input ports.

        Args:
            **ports: Mapping from valid port identifiers to type specifications
                (such as `File`, `String(default='hi')`, `Opt(Int)`, or an `Enum` subclass).

        Raises:
            SophiosError: With `E102` if any port name is invalid or reserved.
            TypeError: If any port value is not a valid `sophios.api.python.types` spec.
        """
        specs: dict[str, _TypeSpec] = {}
        handles: dict[str, _SymExpr] = {}
        for name, raw in ports.items():
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_PORT_NAMES:
                _fail(diagnostics.Code.E102, f"Invalid input port name {name!r}", "Use a non-reserved identifier.")
            sp = as_type_spec(raw)
            specs[name] = sp
            handles[name] = _SymExpr(sp.typ, ref_name=name, is_input_port=True, declared=((name, sp),))
        self._specs = specs
        self._handles = handles

    def __getattr__(self, name: str) -> _SymExpr:
        if name in self._handles:
            return self._handles[name]
        raise AttributeError(f"Unknown input port {name!r}")

    def wic_dict(self) -> dict[str, str]:
        """Return canonical 0.2.0 `inputs:` mapping."""
        return {
            name: lift.format_port_decl(abt.PortDecl(name, sp.typ, sp.default))
            for name, sp in self._specs.items()
        }


class Outputs:
    """Named output port table for a `Tool` or `Workflow`.

    Pass output captures (`stdout`, `stderr`, `path(...)`, `glob(...)`, `text(...)`)
    when declaring a `Tool`, or step output handles / constants when declaring a `Workflow`.
    """

    def __init__(self, **outputs: TypingAny) -> None:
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
        if self.network is not None and not isinstance(self.network, bool):
            _fail(diagnostics.Code.E102, "`network` must be a bool", "Pass `True` or `False` for `network`.")
        if self.memory is not None:
            _, ds = syntax.parse_quantity(self.memory, "bytes")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        if self.disk is not None:
            _, ds = syntax.parse_quantity(self.disk, "bytes")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        if self.time is not None:
            _, ds = syntax.parse_quantity(self.time, "time")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        for name, value in (("gpu_runtime", self.gpu_runtime), ("gpu_capability", self.gpu_capability)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                _fail(
                    diagnostics.Code.E102,
                    f"`{name}` must be a non-blank string, got {value!r}",
                    f"Omit `{name}` or pass a non-blank string.",
                )

    def to_wic_dict(self) -> schema.NeedsDict:
        """Serialize to a 0.2.0 `NeedsDict`."""
        d: schema.NeedsDict = {}
        if self.cores is not None:
            d["cores"] = self.cores
        if self.memory is not None:
            d["memory"] = self.memory
        if self.disk is not None:
            d["disk"] = self.disk
        if self.gpus is not None:
            d["gpus"] = self.gpus
        if self.time is not None:
            d["time"] = self.time
        if self.network is not None:
            d["network"] = self.network
        if self.gpu_runtime is not None:
            d["gpu_runtime"] = self.gpu_runtime
        if self.gpu_capability is not None:
            d["gpu_capability"] = self.gpu_capability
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
        if not isinstance(self.port, _SymExpr) or not self.port.is_input_port or self.port.ref_name is None:
            _fail(diagnostics.Code.E102, "`Stage.port` must be a `Tool` input port handle", "Pass `inp.<port>`.")
        if "." in self.port.ref_name:
            _fail(diagnostics.Code.E102, "`Stage.port` must name a top-level input port", "Stage the port itself.")

    def to_wic_dict(self) -> schema.StageInputDict:
        """Serialize to a 0.2.0 `StageInputDict`."""
        assert self.port.ref_name is not None
        d: schema.StageInputDict = {"input": self.port.ref_name, "as": self.as_path}
        if self.writable:
            d["writable"] = True
        return d


@dataclass(frozen=True, slots=True)
class StageText:
    """Materialize a templated UTF-8 text file inside the task working directory.

    Attributes:
        text: File contents (may contain `{port}` template placeholders).
        as_path: Relative destination path inside the task working directory.
    """

    text: str
    as_path: str

    def to_wic_dict(self) -> schema.StageTextDict:
        """Serialize to a 0.2.0 `StageTextDict`."""
        return {"text": self.text, "as": self.as_path}
