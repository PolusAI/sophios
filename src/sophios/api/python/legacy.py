"""Quarantined CWL v1.2 `CommandLineTool` builder (`sophios.api.python.legacy`).

Builds and validates standard CWL v1.2 `CommandLineTool` documents with zero
imports from legacy compiler packages. Cross into 0.2.0 workflows explicitly
via `Tool.from_clt(clt)`.
"""
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
import re
import tempfile
from typing import Any, Final, Self

import cwltool.context
import cwltool.load_tool
from cwltool.process import custom_schemas, use_custom_schema
from schema_salad.fetcher import DefaultFetcher

from sophios.surface import syntax

__all__ = [
    "CommandLineTool",
    "Field",
    "Fields",
    "Input",
    "Inputs",
    "Output",
    "Outputs",
    "ToolBuilderValidationError",
    "ValidationResult",
    "cwl",
    "validate_cwl_document",
]

_UNSET: Final = object()
_IDENT_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NAMESPACES: Final = {
    "cwltool": "http://commonwl.org/cwltool#",
    "edam": "https://edamontology.org/",
}
_SCHEMAS: Final = {
    "edam": "https://raw.githubusercontent.com/edamontology/edamontology/master/EDAM_dev.owl",
}
_EXTENSIONS: Final = (
    ("v1.0", "extensions.yml"),
    ("v1.1", "extensions-v1.1.yml"),
    ("v1.2", "extensions-v1.2.yml"),
)
_EXTENSION_NS: Final = "http://commonwl.org/cwltool"


def _has_js_expr(node: Any) -> bool:
    match node:
        case str():
            return "$(" in node or "${" in node
        case list():
            return any(_has_js_expr(item) for item in node)
        case Mapping():
            return any(_has_js_expr(v) for v in node.values())
        case _:
            return False


def _set_opt(target: dict[str, Any], key: str, value: Any) -> None:
    if value is not None:
        target[key] = value


def _normalize_cwl_type(type_: Any) -> Any:
    if isinstance(type_, str) and type_.endswith("?"):
        return ["null", _normalize_cwl_type(type_[:-1])]
    if isinstance(type_, str) and type_.endswith("[]"):
        return {"type": "array", "items": _normalize_cwl_type(type_[:-2])}
    return type_


def _is_optional_cwl_type(type_: Any) -> bool:
    norm = _normalize_cwl_type(type_)
    return isinstance(norm, list) and "null" in norm


class _CWLTypes:
    """CWL v1.2 type constructors for `Input`, `Output`, and `Field`."""

    __slots__ = ()

    null = "null"
    boolean = "boolean"
    int = "int"
    long = "long"
    float = "float"
    double = "double"
    string = "string"
    file = "File"
    directory = "Directory"

    def optional(self, type_: Any) -> Any:
        """Return `['null', type_]` unless already optional."""
        norm = _normalize_cwl_type(type_)
        return norm if _is_optional_cwl_type(norm) else [self.null, norm]

    def array(self, items: Any) -> dict[str, Any]:
        """Return `{type: array, items: ...}`."""
        return {"type": "array", "items": _normalize_cwl_type(items)}

    def enum(self, *symbols: str, name: str | None = None) -> dict[str, Any]:
        """Return `{type: enum, symbols: [...]}`."""
        d: dict[str, Any] = {"type": "enum", "symbols": list(symbols)}
        _set_opt(d, "name", name)
        return d

    def record(self, fields: Mapping[str, "Field"] | list[dict[str, Any]], *, name: str | None = None) -> dict[str, Any]:
        """Return `{type: record, fields: [...]}`."""
        if isinstance(fields, Mapping):
            rendered_fields = [spec.to_dict(fname) for fname, spec in fields.items()]
        else:
            rendered_fields = list(fields)
        d: dict[str, Any] = {"type": "record", "fields": rendered_fields}
        _set_opt(d, "name", name)
        return d


cwl = _CWLTypes()


@dataclass(slots=True)
class Field:
    """Record field specification for `cwl.record(...)`."""

    type_: Any
    label_text: str | None = None
    doc_text: str | list[str] | None = None

    def label(self, text: str) -> Self:
        """Set field `label`."""
        self.label_text = text
        return self

    def doc(self, text: str | list[str]) -> Self:
        """Set field `doc`."""
        self.doc_text = text
        return self

    def to_dict(self, name: str) -> dict[str, Any]:
        """Render to a CWL record field dictionary."""
        d: dict[str, Any] = {"name": name, "type": _normalize_cwl_type(self.type_)}
        _set_opt(d, "label", self.label_text)
        _set_opt(d, "doc", self.doc_text)
        return d


@dataclass(slots=True)
class Input:
    """CWL `CommandInputParameter` specification."""

    type_: Any
    default: Any = _UNSET
    flag: str | None = None
    prefix: str | None = None
    position: int | None = None
    separate: bool | None = None
    item_separator: str | None = None
    value_from: str | None = None
    shell_quote: bool | None = None
    format: str | list[str] | None = None
    secondary_files: str | list[str] | None = None
    load_contents: bool | None = None
    label_text: str | None = None
    doc_text: str | list[str] | None = None
    name: str | None = field(default=None, init=False)

    def label(self, text: str) -> Self:
        """Set input `label`."""
        self.label_text = text
        return self

    def doc(self, text: str | list[str]) -> Self:
        """Set input `doc`."""
        self.doc_text = text
        return self

    def to_dict(self, name: str) -> dict[str, Any]:
        """Render to a CWL input parameter mapping."""
        d: dict[str, Any] = {"type": _normalize_cwl_type(self.type_)}
        if self.default is not _UNSET:
            d["default"] = str(self.default) if isinstance(self.default, Path) else self.default
        _set_opt(d, "label", self.label_text)
        _set_opt(d, "doc", self.doc_text)
        _set_opt(d, "format", self.format)
        _set_opt(d, "secondaryFiles", self.secondary_files)
        _set_opt(d, "loadContents", self.load_contents)
        binding: dict[str, Any] = {}
        eff_prefix = self.prefix if self.prefix is not None else self.flag
        _set_opt(binding, "prefix", eff_prefix)
        _set_opt(binding, "position", self.position)
        _set_opt(binding, "separate", self.separate)
        _set_opt(binding, "itemSeparator", self.item_separator)
        _set_opt(binding, "valueFrom", self.value_from)
        _set_opt(binding, "shellQuote", self.shell_quote)
        if binding:
            d["inputBinding"] = binding
        del name
        return d


@dataclass(slots=True)
class Output:
    """CWL `CommandOutputParameter` specification."""

    type_: Any
    glob: str | list[str] | None = None
    load_contents: bool | None = None
    output_eval: str | None = None
    format: str | list[str] | None = None
    secondary_files: str | list[str] | None = None
    label_text: str | None = None
    doc_text: str | list[str] | None = None
    name: str | None = field(default=None, init=False)

    @classmethod
    def stdout(cls) -> Self:
        """Shortcut for `type: stdout` output parameter."""
        return cls("stdout")

    @classmethod
    def stderr(cls) -> Self:
        """Shortcut for `type: stderr` output parameter."""
        return cls("stderr")

    def label(self, text: str) -> Self:
        """Set output `label`."""
        self.label_text = text
        return self

    def doc(self, text: str | list[str]) -> Self:
        """Set output `doc`."""
        self.doc_text = text
        return self

    def to_dict(self, name: str) -> dict[str, Any]:
        """Render to a CWL output parameter mapping."""
        d: dict[str, Any] = {"type": _normalize_cwl_type(self.type_)}
        _set_opt(d, "label", self.label_text)
        _set_opt(d, "doc", self.doc_text)
        _set_opt(d, "format", self.format)
        _set_opt(d, "secondaryFiles", self.secondary_files)
        binding: dict[str, Any] = {}
        _set_opt(binding, "glob", self.glob)
        _set_opt(binding, "loadContents", self.load_contents)
        _set_opt(binding, "outputEval", self.output_eval)
        if binding:
            d["outputBinding"] = binding
        del name
        return d


class _SpecTable[T]:
    """Ordered mapping of named parameter specs exposing attribute lookup."""

    def __init__(self, expected_cls: type[T], items: Mapping[str, T]) -> None:
        store: dict[str, T] = {}
        for k, v in items.items():
            if not _IDENT_RE.match(k):
                raise ValueError(f"Invalid parameter identifier {k!r}")
            if not isinstance(v, expected_cls):
                raise TypeError(f"Parameter {k!r} must be a {expected_cls.__name__} instance")
            if hasattr(v, "name"):
                setattr(v, "name", k)
            store[k] = v
        self._items = store

    def __getattr__(self, name: str) -> T:
        if name in self._items:
            return self._items[name]
        raise AttributeError(f"No parameter named {name!r}")

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> Any:
        """Iterate `(name, spec)` pairs."""
        return self._items.items()


class Inputs(_SpecTable[Input]):
    """Named `Input` declarations for `CommandLineTool`."""

    def __init__(self, **inputs: Input) -> None:
        super().__init__(Input, inputs)

    def to_dict(self) -> dict[str, Any]:
        """Render CWL `inputs` mapping."""
        return {k: v.to_dict(k) for k, v in self._items.items()}


class Outputs(_SpecTable[Output]):
    """Named `Output` declarations for `CommandLineTool`."""

    def __init__(self, **outputs: Output) -> None:
        super().__init__(Output, outputs)

    def to_dict(self) -> dict[str, Any]:
        """Render CWL `outputs` mapping."""
        return {k: v.to_dict(k) for k, v in self._items.items()}


class Fields(Mapping[str, Field]):
    """Named `Field` declarations for `cwl.record(...)`."""

    def __init__(self, **fields: Field) -> None:
        self._table = _SpecTable(Field, fields)

    def __getitem__(self, key: str) -> Field:
        return self._table._items[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._table)

    def __len__(self) -> int:
        return len(self._table)


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Result of validating a generated CLT with `cwltool`."""

    path: Path
    uri: str
    process: Any


class ToolBuilderValidationError(ValueError):
    """Raised when a generated CLT fails `cwltool` schema validation."""


def _register_extensions() -> None:
    for ver, fname in _EXTENSIONS:
        text = files("cwltool").joinpath(fname).read_text("utf-8")
        if custom_schemas.get(ver) != (_EXTENSION_NS, text):
            use_custom_schema(ver, _EXTENSION_NS, text)


def _validate_cwl_path(path: Path) -> ValidationResult:
    uri = path.resolve().as_uri()
    raw_text = path.read_text(encoding="utf-8")

    class _Serving(DefaultFetcher):
        def fetch_text(self, url: str, content_types: list[str] | None = None) -> str:
            if url == uri:
                return raw_text
            return super().fetch_text(url, content_types)

        def check_exists(self, url: str) -> bool:
            if url == uri or url.startswith(("http://", "https://")):
                return True
            return super().check_exists(url)

    try:
        _register_extensions()
        ctx_init = cwltool.context.LoadingContext({"fetcher_constructor": _Serving, "skip_schemas": True})
        context, doc, resolved = cwltool.load_tool.fetch_document(uri, ctx_init)
        context, resolved_uri = cwltool.load_tool.resolve_and_validate_document(context, doc, resolved)
        try:
            from cwltool.workflow import default_make_tool

            context.construct_tool_object = default_make_tool
            context.disable_js_validation = True
            proc: Any = cwltool.load_tool.make_tool(resolved_uri, context)
        except ImportError:
            proc = None
    except Exception as exc:  # noqa: BLE001 — wrap upstream cwltool/schema-salad errors
        raise ToolBuilderValidationError(f"Generated CommandLineTool failed validation: {path}") from exc
    return ValidationResult(path=path, uri=uri, process=proc)


def validate_cwl_document(document: Mapping[str, Any], *, filename: str = "tool.cwl") -> ValidationResult:
    """Validate a rendered CWL v1.2 `CommandLineTool` mapping via `cwltool`.

    Args:
        document: CWL `CommandLineTool` dictionary (for example from `to_cwl_document()`).
        filename: Virtual filename used inside the temporary validation directory.

    Returns:
        A `ValidationResult` holding the temporary path, URI, and parsed process object.

    Raises:
        ToolBuilderValidationError: If `cwltool` or `schema-salad` rejects the document.
    """
    with tempfile.TemporaryDirectory(prefix="sophios-legacy-clt-") as tmpdir:
        temp_path = Path(tmpdir) / filename
        temp_path.write_text(syntax.dump_yaml(dict(document)), encoding="utf-8")
        return _validate_cwl_path(temp_path)


@dataclass(slots=True)
class CommandLineTool:
    """CWL v1.2 `CommandLineTool` builder for CWL-only features beyond portable `.wic` tools.

    Use this escape hatch when a tool needs inline JavaScript expressions, custom CWL
    `ShellCommandRequirement`, or specialized CWL extensions, then wrap it into a 0.2.0
    workflow via `Tool.from_clt(clt)`.

    Attributes:
        name: Tool `id` written into the CWL document.
        inputs: Named CWL input parameter declarations (`legacy.Inputs`).
        outputs: Named CWL output parameter declarations (`legacy.Outputs`).
        cwl_version: CWL schema version string (defaults to `'v1.2'`).
    """

    name: str
    inputs: Inputs
    outputs: Outputs
    cwl_version: str = field(default="v1.2", kw_only=True)
    label_text: str | None = field(default=None, init=False)
    doc_text: str | list[str] | None = field(default=None, init=False)
    _base_command: list[str] = field(default_factory=list, init=False)
    _arguments: list[str | dict[str, Any]] = field(default_factory=list, init=False)
    _fields: dict[str, Any] = field(default_factory=dict, init=False)
    _requirements: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _hints: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _namespaces: dict[str, str] = field(default_factory=dict, init=False)
    _schemas: list[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.inputs, Inputs):
            raise TypeError("inputs must be a `sophios.api.python.legacy.Inputs` instance")
        if not isinstance(self.outputs, Outputs):
            raise TypeError("outputs must be a `sophios.api.python.legacy.Outputs` instance")

    def _target_reqs(self, as_hint: bool) -> dict[str, dict[str, Any]]:
        return self._hints if as_hint else self._requirements

    def describe(self, label: str | None = None, doc: str | list[str] | None = None) -> Self:
        """Set optional `label` and `doc`."""
        if label is not None:
            self.label_text = label
        if doc is not None:
            self.doc_text = doc
        return self

    def label(self, text: str) -> Self:
        """Set tool `label`."""
        self.label_text = text
        return self

    def doc(self, text: str | list[str]) -> Self:
        """Set tool `doc`."""
        self.doc_text = text
        return self

    def namespace(self, prefix: str, iri: str | None = None) -> Self:
        """Declare `$namespaces` entry (`cwltool` and `edam` know their default IRIs)."""
        resolved = iri if iri is not None else _NAMESPACES.get(prefix)
        if resolved is None:
            raise ValueError(f"Unknown namespace prefix {prefix!r}; pass explicit `iri`")
        self._namespaces[prefix] = resolved
        return self

    def schema(self, iri: str) -> Self:
        """Append ontology IRI (`'edam'` expands to EDAM IRI) to `$schemas`."""
        resolved = _SCHEMAS.get(iri, iri)
        if resolved not in self._schemas:
            self._schemas.append(resolved)
        return self

    def edam(self) -> Self:
        """Declare both `$namespaces.edam` and `$schemas` EDAM ontology."""
        return self.namespace("edam").schema("edam")

    def base_command(self, *parts: str) -> Self:
        """Set `baseCommand`."""
        self._base_command = list(parts)
        return self

    def argument(
        self,
        value: str | None = None,
        *,
        position: int | None = None,
        prefix: str | None = None,
        separate: bool | None = None,
        item_separator: str | None = None,
        value_from: str | None = None,
        shell_quote: bool | None = None,
    ) -> Self:
        """Append a literal word or `CommandLineBinding` entry to `arguments`."""
        has_opts = any(
            x is not None for x in (position, prefix, separate, item_separator, value_from, shell_quote)
        )
        if value is not None and not has_opts:
            self._arguments.append(value)
            return self
        entry: dict[str, Any] = {}
        _set_opt(entry, "valueFrom", value if value is not None else value_from)
        _set_opt(entry, "position", position)
        _set_opt(entry, "prefix", prefix)
        _set_opt(entry, "separate", separate)
        _set_opt(entry, "itemSeparator", item_separator)
        _set_opt(entry, "shellQuote", shell_quote)
        self._arguments.append(entry)
        return self

    def stdin(self, value: str) -> Self:
        """Set `stdin` expression."""
        self._fields["stdin"] = value
        return self

    def stdout(self, value: str) -> Self:
        """Set `stdout` filename or expression."""
        self._fields["stdout"] = value
        return self

    def stderr(self, value: str) -> Self:
        """Set `stderr` filename or expression."""
        self._fields["stderr"] = value
        return self

    def success_codes(self, *codes: int) -> Self:
        """Set `successCodes`."""
        if codes:
            self._fields["successCodes"] = list(codes)
        return self

    def docker(
        self,
        image: str | None = None,
        *,
        docker_pull: str | None = None,
        docker_image_id: str | None = None,
        docker_output_directory: str | None = None,
        as_hint: bool = False,
    ) -> Self:
        """Configure CWL `DockerRequirement` on this tool.

        Args:
            image: Container image tag (`dockerPull` shorthand).
            docker_pull: Explicit `dockerPull` image tag (overrides `image`).
            docker_image_id: Optional `dockerImageId`.
            docker_output_directory: Optional `dockerOutputDirectory`.
            as_hint: Emit under `hints:` instead of `requirements:`.

        Returns:
            This `CommandLineTool` for fluent chaining.
        """
        d: dict[str, Any] = {}
        _set_opt(d, "dockerPull", docker_pull or image)
        _set_opt(d, "dockerImageId", docker_image_id)
        _set_opt(d, "dockerOutputDirectory", docker_output_directory)
        self._target_reqs(as_hint)["DockerRequirement"] = d
        return self

    def resources(
        self,
        *,
        cores: int | float | str | None = None,
        ram: int | float | str | None = None,
        tmpdir: int | float | str | None = None,
        outdir: int | float | str | None = None,
        cores_min: int | float | str | None = None,
        cores_max: int | float | str | None = None,
        ram_min: int | float | str | None = None,
        ram_max: int | float | str | None = None,
        tmpdir_min: int | float | str | None = None,
        tmpdir_max: int | float | str | None = None,
        outdir_min: int | float | str | None = None,
        outdir_max: int | float | str | None = None,
        as_hint: bool = False,
    ) -> Self:
        """Configure `ResourceRequirement`."""
        d: dict[str, Any] = {}
        _set_opt(d, "coresMin", cores_min if cores_min is not None else cores)
        _set_opt(d, "coresMax", cores_max)
        _set_opt(d, "ramMin", ram_min if ram_min is not None else ram)
        _set_opt(d, "ramMax", ram_max)
        _set_opt(d, "tmpdirMin", tmpdir_min if tmpdir_min is not None else tmpdir)
        _set_opt(d, "tmpdirMax", tmpdir_max)
        _set_opt(d, "outdirMin", outdir_min if outdir_min is not None else outdir)
        _set_opt(d, "outdirMax", outdir_max)
        self._target_reqs(as_hint)["ResourceRequirement"] = d
        return self

    def gpu(
        self,
        *,
        cuda_version_min: str | None = None,
        compute_capability: str | None = None,
        device_count_min: int | str | None = None,
        as_hint: bool = True,
    ) -> Self:
        """Configure `cwltool:CUDARequirement` (emitted as a hint by default).

        Args:
            cuda_version_min: Minimum CUDA version string (for example `'12.6'`).
            compute_capability: Minimum GPU compute capability (for example `'8.0'`).
            device_count_min: Minimum GPU count (integer or CWL expression).
            as_hint: Emit under `hints:` (`True`, default) or `requirements:`.

        Returns:
            This `CommandLineTool` for fluent chaining.
        """
        self.namespace("cwltool")
        d: dict[str, Any] = {}
        _set_opt(d, "cudaVersionMin", cuda_version_min)
        _set_opt(d, "cudaComputeCapability", compute_capability)
        _set_opt(d, "cudaDeviceCountMin", device_count_min)
        self._target_reqs(as_hint)["cwltool:CUDARequirement"] = d
        return self

    def stage(
        self,
        reference: Input,
        *,
        writable: bool = False,
        entryname: str | None = None,
        as_hint: bool = False,
    ) -> Self:
        """Stage an `inputs.<name>` `Input` into `InitialWorkDirRequirement.listing`."""
        if not isinstance(reference, Input) or reference.name is None:
            raise TypeError("`stage()` expects a named `inputs.<port>` `Input` reference")
        dirent: dict[str, Any] = {"entry": f"$(inputs.{reference.name})"}
        if entryname is not None:
            dirent["entryname"] = entryname
        if writable:
            dirent["writable"] = True
        payload = self._target_reqs(as_hint).setdefault("InitialWorkDirRequirement", {})
        listing = payload.setdefault("listing", [])
        if not isinstance(listing, list):
            raise TypeError("InitialWorkDirRequirement listing must be a list")
        listing.append(dirent)
        return self

    def initial_workdir(self, listing: list[dict[str, Any] | str], *, as_hint: bool = False) -> Self:
        """Set `InitialWorkDirRequirement.listing` explicitly."""
        self._target_reqs(as_hint)["InitialWorkDirRequirement"] = {"listing": list(listing)}
        return self

    def env_var(self, name: str, value: str, *, as_hint: bool = False) -> Self:
        """Append an `EnvVarRequirement.envDef` entry."""
        payload = self._target_reqs(as_hint).setdefault("EnvVarRequirement", {})
        defs = payload.setdefault("envDef", [])
        defs.append({"envName": name, "envValue": value})
        return self

    def inline_javascript(self, *expression_lib: str, as_hint: bool = False) -> Self:
        """Configure `InlineJavascriptRequirement`."""
        d: dict[str, Any] = {}
        if expression_lib:
            d["expressionLib"] = list(expression_lib)
        self._target_reqs(as_hint)["InlineJavascriptRequirement"] = d
        return self

    def shell_command(self, *, as_hint: bool = False) -> Self:
        """Configure `ShellCommandRequirement`."""
        self._target_reqs(as_hint)["ShellCommandRequirement"] = {}
        return self

    def network_access(self, enable: bool | str = True, *, as_hint: bool = False) -> Self:
        """Configure `NetworkAccess`."""
        self._target_reqs(as_hint)["NetworkAccess"] = {"networkAccess": enable}
        return self

    def time_limit(self, seconds: int | str, *, as_hint: bool = False) -> Self:
        """Configure `ToolTimeLimit`."""
        self._target_reqs(as_hint)["ToolTimeLimit"] = {"timelimit": seconds}
        return self

    def to_cwl_document(self) -> dict[str, Any]:
        """Render the `CommandLineTool` as a CWL v1.2 dictionary."""
        doc: dict[str, Any] = {
            "cwlVersion": self.cwl_version,
            "class": "CommandLineTool",
            "id": self.name,
        }
        _set_opt(doc, "label", self.label_text)
        _set_opt(doc, "doc", self.doc_text)
        if len(self._base_command) == 1:
            doc["baseCommand"] = self._base_command[0]
        elif self._base_command:
            doc["baseCommand"] = list(self._base_command)
        if self._arguments:
            doc["arguments"] = list(self._arguments)
        doc.update(self._fields)
        doc["inputs"] = self.inputs.to_dict()
        doc["outputs"] = self.outputs.to_dict()

        reqs = dict(self._requirements)
        has_js_req = "InlineJavascriptRequirement" in reqs or "InlineJavascriptRequirement" in self._hints
        if not has_js_req and _has_js_expr(doc):
            reqs["InlineJavascriptRequirement"] = {}
        if reqs:
            doc["requirements"] = [{"class": k, **v} for k, v in reqs.items()]
        if self._hints:
            doc["hints"] = [{"class": k, **v} for k, v in self._hints.items()]
        if self._namespaces:
            doc["$namespaces"] = dict(self._namespaces)
        if self._schemas:
            doc["$schemas"] = list(self._schemas)
        return doc

    def to_cwl_yaml(self) -> str:
        """Serialize `to_cwl_document()` as YAML 1.2 text."""
        return syntax.dump_yaml(self.to_cwl_document())

    def write_cwl(self, path: str | Path, *, validate: bool = False) -> Path:
        """Write the rendered CWL v1.2 YAML document to `path`.

        Args:
            path: Destination `.cwl` path (parent directories are created automatically).
            validate: If `True`, validate the written file with `cwltool`.

        Returns:
            Resolved `Path` written to disk.

        Raises:
            ToolBuilderValidationError: If `validate=True` and `cwltool` rejects the file.
        """
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(self.to_cwl_yaml(), encoding="utf-8")
        if validate:
            _validate_cwl_path(out_path)
        return out_path

    def validate(self) -> ValidationResult:
        """Validate this `CommandLineTool` with `cwltool` in a temporary directory.

        Returns:
            A `ValidationResult` describing the validated CWL process.

        Raises:
            ToolBuilderValidationError: If `cwltool` rejects the rendered document.
        """
        return validate_cwl_document(self.to_cwl_document(), filename=f"{self.name}.cwl")
