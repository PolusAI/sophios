"""Resolve a parsed document against an explicit immutable registry snapshot.

Resolution does no discovery and parses no workflow: workflows are values in
``RegistrySnapshot``, and each tool file in it is read when a step first runs
it.  A ``wic: steps:`` key or ``ranksame`` entry that addresses no step is
recorded as a ``wic068`` note and ignored.
"""
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Iterable, Mapping, Protocol, TypeVar

from ..lang import (
    Document,
    EdgeDef,
    EdgeRef,
    InlineLiteral,
    InputRecord,
    Key,
    OutputBinding,
    ParseResult,
    PassthroughRef,
    SophiosErrorCode,
    SourceSpan,
    StepKey,
    ToolDocument,
    UnresolvedName,
    WicSidecar,
)
from ..lang.diagnostics import Diagnostic, Diagnostics, Locator, SophiosError
from ..lang.nodes import GraphvizEntry, InputValue, Step, Value
from ..lang.tools import ToolNode, ToolPort, stem
from ..lang.types import Atom, PortDeclaration
from ..lang.values import read_value
from ..lang import versions
from ..lang.versions import Syntax
from .declared import ADAPTER
from .check import CheckedDocument, check as check_document
from .foreign import ForeignReader
from .types import RegistryKey


class ToolSource(Protocol):
    """What the registry holds of a tool: where it is, and the node it reads as when first asked."""

    @property
    def run_path(self) -> str:
        """Where the tool is, or is named as."""

    @property
    def from_file(self) -> bool:
        """Whether `run_path` is the tool's own file."""

    @property
    def node(self) -> ToolNode:
        """The tool as a node."""

    def read(self) -> None:
        """Read the tool; raises `SophiosError` for one that cannot be read."""


class ToolId(Protocol):
    """How the registry's index names a tool: the stem of its file under the namespace it was found in."""

    @property
    def stem(self) -> str:
        """The file name without its extension."""

    @property
    def plugin_ns(self) -> str:
        """The namespace."""


_Id = TypeVar('_Id', bound=ToolId)


@dataclass(frozen=True)
class ToolDefinition:
    """An owned snapshot of one runnable process definition."""

    key: RegistryKey
    source: ToolSource

    @property
    def run_path(self) -> str:
        """Where the tool is, or is named as."""
        return self.source.run_path

    @property
    def from_file(self) -> bool:
        """Whether `run_path` is the tool's own file."""
        return self.source.from_file

    @cached_property
    def node(self) -> ToolNode:
        """The tool as a node, read when first asked: the snapshot's own, read only for a tool a step runs."""
        return self.source.node


#: Why a tool is not a valid process, or None when it is: what `resolve` asks of each tool a step runs, before it
#: reads the tool. Resolution touches no file, so a caller that validates supplies this.
ToolCheck = Callable[[ToolDefinition], str | None]


@dataclass(frozen=True, slots=True)
class WorkflowSource:
    """One named workflow, parsed once by whoever read it, supplied as data.

    The parse diagnostics travel with the document: Resolve reports them
    only for a workflow a step actually calls.
    """

    key: RegistryKey
    parsed: ParseResult
    #: Where the file is, which its own ``run:`` paths are relative to.
    directory: Path | None = None


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    """All environment-dependent inputs to one resolution, copied and sorted."""

    tools: tuple[ToolDefinition, ...] = ()
    workflows: tuple[WorkflowSource, ...] = ()
    #: The name each ``run:`` path was registered under, by the directory of
    #: the document that wrote it: the same spelling beside two documents is
    #: two files. A path with no entry names no file beside its document.
    run_names: tuple[tuple[Path, str, str], ...] = ()
    #: Where the root document is, for the ``run:`` paths it writes.
    root_directory: Path | None = None
    #: What the door sets in an inline ``run:`` body before it is identified: the version it is read as.
    stamp: tuple[tuple[str, Value], ...] = ()

    @classmethod
    def from_tools(cls, tools: Mapping[_Id, ToolSource], *,
                   workflows: Mapping[tuple[str, str], ParseResult] | None = None,
                   directories: Mapping[tuple[str, str], Path] | None = None,
                   run_names: Mapping[tuple[Path, str], str] | None = None,
                   root_directory: Path | None = None,
                   stamp: tuple[tuple[str, Value], ...] = ()) -> 'RegistrySnapshot':
        """Own a deterministic snapshot of the legacy public registry."""
        definitions = tuple(sorted((
            ToolDefinition(RegistryKey(step_id.plugin_ns, step_id.stem), tool)
            for step_id, tool in tools.items()
        ), key=lambda item: item.key))
        sources = tuple(sorted((
            WorkflowSource(RegistryKey(namespace, name), parsed, (directories or {}).get((namespace, name)))
            for (namespace, name), parsed in (workflows or {}).items()
        ), key=lambda item: item.key))
        named = tuple(sorted((directory, run, name) for (directory, run), name in (run_names or {}).items()))
        return cls(definitions, sources, named, root_directory, stamp)

    def tool(self, key: RegistryKey) -> ToolDefinition | None:
        """Look up a tool without exposing a mutable mapping."""
        return next((tool for tool in self.tools if tool.key == key), None)

    def workflow(self, key: RegistryKey) -> WorkflowSource | None:
        """Look up a parsed workflow without touching a path."""
        return next((workflow for workflow in self.workflows if workflow.key == key), None)

    def run_name(self, directory: Path | None, run: str) -> str | None:
        """The name ``run`` was registered under beside ``directory``, if it named a file."""
        return next((name for where, spelled, name in self.run_names
                     if where == directory and spelled == run), None)


@dataclass(frozen=True, slots=True)
class ResolvedPort:
    """A named process port with its complete declaration."""

    name: str
    declaration: PortDeclaration


@dataclass(frozen=True, slots=True)
class ResolvedProcess:
    """The process a step names, including a recursively resolved workflow."""

    key: RegistryKey
    run_path: str
    inputs: tuple[ResolvedPort, ...]
    outputs: tuple[ResolvedPort, ...]
    #: The tool it runs; None for a called workflow, which `child` holds.
    node: ToolNode | None = None
    child: 'ResolvedDocument | None' = None


@dataclass(frozen=True, slots=True)
class ResolvedStep:
    """One authored occurrence paired with the process it invokes."""

    source: Step
    process: ResolvedProcess
    sidecar: WicSidecar | None = None


@dataclass(frozen=True, slots=True)
class ResolvedDocument:
    """A document after every process identity and interface is known."""

    name: str
    source: Document
    steps: tuple[ResolvedStep, ...]
    #: The language version it is read under.
    lang_version: str
    #: Where its file is, which a relative location it writes is read against;
    #: None for a document no file holds, which the Python API builds.
    directory: Path | None = None


@dataclass(frozen=True, slots=True)
class Resolved:
    """Resolution result: a document when successful and all diagnostics."""

    document: ResolvedDocument | None
    diagnostics: Diagnostics


def resolve(document: Document, registry: RegistrySnapshot, *, reader: ForeignReader, name: str = 'workflow',
            check: ToolCheck | None = None, lang_version: str | None = None) -> Resolved:
    """Resolve ``document`` solely from ``registry`` and explicit arguments.

    ``check``, when given, is asked of each tool a step runs before the tool is read: a refusal is ``wic057``
    at the step, and every step is checked, so one resolution reports every tool refused. ``reader`` reads the
    refusals of a called workflow's ports. ``lang_version`` is the version of the root when it is untagged.
    """
    selected, selection_diagnostics = _select_implementation(document, registry)
    if selected is None:
        return Resolved(None, selection_diagnostics)
    diagnostics = Diagnostics()
    asked = versions.NEWEST if lang_version is None else versions.known(lang_version)
    version = _version(document, selected, asked, diagnostics)
    document = selected
    reported: set[tuple[str, str]] = set()
    _report_stale_keys(document.sidecar, document, name, reported, diagnostics)
    resolved, doc_diagnostics = _resolve_document(
        document, registry, name, (), reported, registry.root_directory, check, reader, version)
    _copy_diagnostics(diagnostics, doc_diagnostics)
    _copy_diagnostics(diagnostics, selection_diagnostics)
    return Resolved(resolved if not diagnostics.has_errors else None, diagnostics)


def _resolve_document(document: Document, registry: RegistrySnapshot, name: str,
                      trail: tuple[RegistryKey, ...], reported: set[tuple[str, str]],
                      directory: Path | None, check: ToolCheck | None, reader: ForeignReader, version: str) \
        -> tuple[ResolvedDocument, Diagnostics]:
    counts = Counter(step.id for step in document.steps)
    sidecars = tuple(step_sidecar(document.sidecar, index, step.id, counts[step.id])
                     for index, step in enumerate(document.steps, start=1))
    # Its `wic: steps: (N, name):` body contributes to each step, and the document it makes is checked, before
    # anything is looked up.
    assembled = replace(document, steps=tuple(map(_contributed_step, document.steps, sidecars)))
    checked, diagnostics = check_document(assembled, name, root=not trail)
    if checked is None:
        return ResolvedDocument(name, assembled, (), version, directory), diagnostics
    return _resolve_steps(checked, sidecars, registry, name, trail, reported, directory, check, reader, diagnostics,
                          version)


def _resolve_steps(checked: CheckedDocument, sidecars: tuple[WicSidecar | None, ...], registry: RegistrySnapshot,
                   name: str, trail: tuple[RegistryKey, ...], reported: set[tuple[str, str]], directory: Path | None,
                   check: ToolCheck | None, reader: ForeignReader, diagnostics: Diagnostics, version: str
                   ) -> tuple[ResolvedDocument, Diagnostics]:
    """The process each step of a checked document runs: the one stage of Resolve that looks anything up, so it is
    handed only a document `check` made."""
    steps = tuple(ResolvedStep(step, process, sidecar) for index, (step, sidecar)
                  in enumerate(zip(checked.document.steps, sidecars, strict=True), start=1)
                  if (process := _resolve_process(step, index, sidecar, registry, trail, diagnostics, reported,
                                                  directory, check, reader, version)) is not None)
    return ResolvedDocument(name, checked.document, steps, version, directory), diagnostics


def _declaration_process(key: RegistryKey, step: Step) -> ResolvedProcess:
    """The open process a declaration step runs: one input of any type for each input the step binds."""
    ports = tuple(ToolPort(port, PortDeclaration(Atom.ANY)) for port, _ in step.inputs)
    node = ToolNode(run_path=ADAPTER, inputs=ports, outputs=(), workflow=False, namespaces=(), document=None,
                    sealed=None, own=None)
    return ResolvedProcess(key, ADAPTER, tuple(ResolvedPort(port.name, port.declaration) for port in ports), (), node)


def _resolve_process(step: Step, index: int, sidecar: WicSidecar | None, registry: RegistrySnapshot,
                     trail: tuple[RegistryKey, ...], diagnostics: Diagnostics, reported: set[tuple[str, str]],
                     directory: Path | None, check: ToolCheck | None, reader: ForeignReader,
                     version: str) -> ResolvedProcess | None:
    namespace = namespace_of(sidecar)
    run = dict(step.interpreted).get('run')
    name = stem(run if isinstance(run, str) else step.id)
    own_name = _own_run_name(step, registry, directory)
    own_key = RegistryKey(namespace, own_name or name)
    key = own_key if registry.tool(own_key) is not None or registry.workflow(own_key) is not None \
        else RegistryKey(namespace, name)

    # A tool and workflow may share a stem: an ordinary step prefers the tool,
    # falling back to a workflow only when no tool exists.
    explicit_workflow = step.id.endswith('.wic') \
        or (isinstance(run, str) and run.endswith('.wic'))
    tool = registry.tool(key)
    if tool is None and isinstance(run, str):
        tool = registry.tool(RegistryKey(namespace, stem(run)))
    workflow = registry.workflow(key) if explicit_workflow or tool is None else None
    if workflow is None and explicit_workflow:
        workflow = registry.workflow(RegistryKey(namespace, stem(step.id)))
    if workflow is not None:
        return _resolve_workflow(step, sidecar, workflow, registry, trail, diagnostics, reported, check, reader,
                                 version)

    if tool is None:
        if name == ADAPTER:
            return _declaration_process(key, step)
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          f'process {namespace}/{name} is absent from the supplied registry',
                          step.span)
        return None
    try:
        tool.source.read()  # a tool file is read when a step runs it
    except SophiosError as error:  # a tool file is read here, when a step runs it
        for diagnostic in error.diagnostics:  # one in the tool's own file stays where it says
            # A file that is no tool, named by a step, is a workflow the step runs wrongly.
            code = (SophiosErrorCode.SUBWORKFLOW_INVALID if diagnostic.code is SophiosErrorCode.INVALID_TOOL
                    else diagnostic.code)
            diagnostics.error(code, diagnostic.message, diagnostic.span or step.span,
                              Locator(step=step.id, index=index))
        return None
    if check is not None and (refusal := check(tool)) is not None:
        diagnostics.error(SophiosErrorCode.TOOL_REFUSED,
                          f'step {step.id!r} runs {tool.run_path}, which cwltool refuses:\n{refusal}',
                          step.span, Locator(step=step.id, index=index))
        return None
    node = tool.node
    # A packed document was read as its `main` where the tool was loaded, so it is the process's own class.
    if node.workflow:
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          _foreign_workflow_step(step, tool, own_name, directory), step.span)
        return None
    written = step.tool or node.document
    if written is not None:
        check_tool_version(written, tool.run_path, version, at=step.span, diagnostics=diagnostics)
    return ResolvedProcess(
        tool.key,
        tool.run_path,
        tuple(ResolvedPort(port.name, port.declaration) for port in node.inputs),
        tuple(ResolvedPort(port.name, port.declaration) for port in node.outputs),
        node,
    )


def _resolve_workflow(step: Step, sidecar: WicSidecar | None, workflow: WorkflowSource,
                      registry: RegistrySnapshot, trail: tuple[RegistryKey, ...],
                      diagnostics: Diagnostics, reported: set[tuple[str, str]],
                      check: ToolCheck | None, reader: ForeignReader, caller: str) -> ResolvedProcess | None:
    key = workflow.key
    if key in trail:
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          f'workflow cycle reaches {key.namespace}/{key.name}', step.span)
        return None
    parsed = workflow.parsed
    _copy_diagnostics(diagnostics, parsed.diagnostics)
    if parsed.document is None:
        return None
    inherited = _inherit_parameters(parsed.document, sidecar)
    # A called workflow selects its implementation exactly as a root one does.
    source, selection = _select_implementation(inherited, registry)
    _copy_diagnostics(diagnostics, selection)
    if source is None:
        return None
    for stale in (parsed.document.sidecar, sidecar) if source is inherited else (source.sidecar,):
        _report_stale_keys(stale, source, key.name, reported, diagnostics)
    # The document's own tag, not one the call site lends it, decides its version.
    version = _version(parsed.document, parsed.document if source is inherited else source, caller, diagnostics)
    if (refusal := versions.call(caller, version, key.name)) is not None:
        diagnostics.error(SophiosErrorCode.LANG_VERSION_TOO_OLD, refusal, step.span)
    child, child_diagnostics = _resolve_document(source, registry, key.name, trail + (key,), reported,
                                                 workflow.directory, check, reader, version)
    _copy_diagnostics(diagnostics, child_diagnostics)
    interface = _workflow_interface(source, key, diagnostics, reader)
    if interface is None:
        return None
    return ResolvedProcess(key, key.name, *interface, child=child)


def _foreign_workflow_step(step: Step, tool: ToolDefinition, own_name: str | None, directory: Path | None) -> str:
    """Why a step whose process is a CWL ``class: Workflow`` is refused, and what works.

    The step would run a copy of the file without the files its own steps run,
    and the calling workflow would lack ``SubworkflowFeatureRequirement``.
    A document with no ``directory`` was not read from a file: the Python API
    built it, and its steps' files are the ``clt_path`` each ``Step`` was given.
    ``--allow_raw_cwl`` runs a CWL Workflow file on its own, so it is offered
    for a file and not for an inline body.
    """
    step_runs = f'step {step.id!r} runs'
    cannot = 'Sophios cannot embed a CWL Workflow as a step'
    if directory is None:
        return (f'{step_runs} {tool.run_path}, a CWL Workflow given in Python as its clt_path. {cannot}: '
                'build it in Python as a nested Workflow of Steps, or run the CWL Workflow on its own '
                f'with sophios --yaml {tool.run_path} --allow_raw_cwl')
    as_wic = 'write it as a .wic subworkflow (on search_paths_wic, or beside this document as run: <name>.wic)'
    run = dict(step.interpreted).get('run')
    if isinstance(run, dict):
        return f'{step_runs} an inline run: body that is a CWL Workflow. {cannot}: {as_wic}'
    where = (f'run: {run}, a CWL Workflow' if tool.key.name == own_name
             else f'{tool.run_path}, a CWL Workflow from the tool search paths (search_paths_cwl)')
    return f'{step_runs} {where}. {cannot}: {as_wic}, or run the CWL Workflow on its own with --allow_raw_cwl'


def _own_run_name(step: Step, registry: RegistrySnapshot, directory: Path | None) -> str | None:
    """The name the front door registered a step's own ``run:`` under, if it registered one."""
    run = dict(step.interpreted).get('run')
    if isinstance(run, dict):
        assert directory is not None and registry.root_directory is not None, 'an inline body was read from a document'
        return inline_run_name(step.id, run, path_from_root(directory, registry.root_directory), registry.stamp)
    return registry.run_name(directory, run) if isinstance(run, str) else None


def path_from_root(path: Path, root: Path) -> str:
    """``path`` from the root document's directory, so a name made from it does not depend on where the checkout is."""
    try:
        return os.path.relpath(path, root)
    except ValueError:  # Windows: the path and the root directory are on different drives
        return path.as_posix()


def inline_run_name(step_id: str, run: Mapping[str, Value], document_dir: str,
                    stamp: tuple[tuple[str, Value], ...]) -> str:
    """The registry name of the inline ``run:`` body of the step ``step_id``.

    A body is identified by its content and by the directory of the document
    that writes it (``document_dir``, from the root document's), so two steps
    with the same id but different bodies are different processes, and so are
    two copies of one body in two directories, whose relative references name
    different files. It is identified as it is registered, with the door's ``stamp`` set over it:
    a key of the stamp inside it is ignored.
    """
    identity = json.dumps([document_dir, {**run, **dict(stamp)}], sort_keys=True, default=str)
    return _hashed(stem(step_id), identity)


def run_path_name(run: str, root_relative: str) -> str:
    """The registry name of the file a ``run:`` path resolved to.

    ``root_relative`` is that file's path from the root document's directory,
    so the name does not depend on where the checkout is, and two files with
    one stem are two names.
    """
    return _hashed(stem(run), root_relative)


def _hashed(stem: str, identity: str) -> str:
    return f'{stem}_{sha256(identity.encode("utf-8")).hexdigest()[:8]}'


def _select_implementation(document: Document,
                           registry: RegistrySnapshot) -> tuple[Document | None, Diagnostics]:
    diagnostics = Diagnostics()
    if document.sidecar is None:
        return document, diagnostics
    entries = dict(document.sidecar.entries)
    if 'implementations' not in entries:
        return document, diagnostics
    chosen = entries.get('implementation', entries.get('default_implementation'))
    if not isinstance(chosen, str) or not chosen:
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          'a workflow with implementations needs an implementation selection',
                          document.sidecar.span)
        return None, diagnostics
    # Bodies are written inline in this document, so selection is a lookup.
    selected = dict(document.sidecar.implementations).get(chosen)
    if selected is not None:
        return selected, diagnostics
    namespace = namespace_of(document.sidecar)
    source = registry.workflow(RegistryKey(namespace, chosen))
    if source is None:
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          f'implementation {namespace}/{chosen} is absent from the supplied registry',
                          document.sidecar.span)
        return None, diagnostics
    _copy_diagnostics(diagnostics, source.parsed.diagnostics)
    return source.parsed.document, diagnostics


def _workflow_interface(document: Document, key: RegistryKey, diagnostics: Diagnostics, reader: ForeignReader) \
        -> tuple[tuple[ResolvedPort, ...], tuple[ResolvedPort, ...]] | None:
    """The ports a called workflow declares, or None, reported, when it declares them in a list.

    The parser reads CWL's list form of `inputs:` and `outputs:` as a mapping.
    It leaves a list as written only when it holds an `$import` or `$include`,
    which names ports in a file only cwltool reads, so no step could be checked
    against them.
    """
    for name in document.boundary.listed:
        diagnostics.error(SophiosErrorCode.SUBWORKFLOW_INVALID,
                          f'workflow {key.namespace}/{key.name} lists its {name}: with an $import or $include, '
                          'whose ports only cwltool can read; write them as a mapping to call it',
                          document.span)
    if document.boundary.listed:
        return None
    return (tuple(ResolvedPort(port.name, reader.port(port.declaration, output=False))
                  for port in document.boundary.inputs),
            tuple(ResolvedPort(port.name, reader.port(port.declaration, output=True))
                  for port in document.boundary.outputs))


#: The two keys a `(N, name)` body contributes to the step it names; every
#: other key under it belongs to the child document's own `wic:` block.
_CONTRIBUTED_KEYS = ('in', 'out')

#: The span a contributed value carries when the sidecar it came from has
#: none. The parser gives every `wic:` block a span, so this stands only for a
#: sidecar built in memory, where there is no source position to name.
_CONTRIBUTION_SPAN = SourceSpan('<wic parameter passing>', 1, 1, 1, 1)


def _contributed_step(step: Step, sidecar: WicSidecar | None) -> Step:
    """One step with its contributed `in:`/`out:` applied, the contributor
    winning; a `.wic` step receives nothing, since its body addresses steps
    inside the subworkflow. A contributed `out:` replaces the step's own entirely.
    """
    if sidecar is None or step.id.endswith('.wic'):
        return step
    entries = dict(sidecar.entries)
    span = sidecar.span or _CONTRIBUTION_SPAN
    inputs = step.inputs
    contributed_in = entries.get('in')
    if isinstance(contributed_in, dict):
        bound = dict(step.inputs)
        for name, value in contributed_in.items():
            bound[name] = _contributed_input(value, span)
        inputs = tuple(bound.items())
    contributed_out = entries.get('out')
    outputs = tuple(_contributed_output(entry, span) for entry in contributed_out) \
        if isinstance(contributed_out, list) else step.outputs
    if (inputs, outputs) == (step.inputs, step.outputs):
        return step
    return replace(step, inputs=inputs, outputs=outputs)


def _contributed_input(value: Value, span: SourceSpan) -> InputValue:
    """Read one contributed `in:` value back into the closed input union.

    Accepts either an already-typed tagged construct or its desugared mapping
    spelling; both surfaces mean one thing (.wic reference §3.1).
    """
    match value:
        case InlineLiteral() | EdgeRef() | PassthroughRef() | UnresolvedName() | InputRecord():
            return value
        case {Key.INLINE_INPUT: literal}:
            return InlineLiteral(read_value(literal), span)
        case {Key.ALIAS: name}:
            return EdgeRef(str(name), span)
        case {Key.PASSTHROUGH: expression}:
            return PassthroughRef(str(expression), span)
        case dict() | list():
            return InlineLiteral(read_value(value), span)
        case _:
            return UnresolvedName(str(value), span)


def _contributed_output(entry: Value, span: SourceSpan) -> OutputBinding:
    """Read one contributed `out:` entry -- a bare name, or a single-key
    mapping to a desugared edge definition -- back into an output binding.
    """
    match entry:
        case {**binding} if len(binding) == 1:
            name, anchor = next(iter(binding.items()))
            edge = anchor[Key.ANCHOR] if isinstance(anchor, dict) else None
            return OutputBinding(str(name), None if edge is None else EdgeDef(str(edge), span), span)
        case _:
            return OutputBinding(str(entry), None, span)


def _inherit_parameters(document: Document, sidecar: WicSidecar | None) -> Document:
    """A child document with the calling step's `wic:` body merged into its
    own, the contributor winning; `in:`/`out:` are excluded since they address
    the calling step, not the document it calls.
    """
    if sidecar is None:
        return document
    entries = tuple((key, value) for key, value in sidecar.entries
                    if key not in _CONTRIBUTED_KEYS)
    if not sidecar.steps and not entries:
        return document
    return replace(document, sidecar=_merged_sidecar(
        document.sidecar, WicSidecar(sidecar.steps, entries,
                                     implementations=sidecar.implementations,
                                     graphviz=sidecar.graphviz, span=sidecar.span),
        [step.id for step in document.steps]))


def _merged_sidecar(own: WicSidecar | None, contributed: WicSidecar,
                    ids: Sequence[str] | None = None) -> WicSidecar:
    """`own` with `contributed` merged over it, key by key and step by step. `ids` are the
    step ids of the document both address, when known: a bare id and an `(index, id)` key
    are paired only when each addresses a step of it."""
    if own is None:
        return contributed
    steps = dict(own.steps)
    for key, child in contributed.steps:
        key, inherited = _inherited_step(steps, key, ids)
        steps[key] = child if inherited is None else _merged_sidecar(inherited, child)
    entries = dict(own.entries)
    for name, value in contributed.entries:
        entries[name] = _merged_value(entries.get(name), value)
    return WicSidecar(tuple(steps.items()), tuple(entries.items()),
                      implementations=own.implementations or contributed.implementations,
                      graphviz=contributed.graphviz.merged_over(own.graphviz), span=own.span)


def _inherited_step(steps: dict[StepKey, WicSidecar], key: StepKey,
                    ids: Sequence[str] | None) -> tuple[StepKey, WicSidecar | None]:
    """The key `key` is merged under and the entry of `steps` it is merged over.
    A bare id and an `(index, id)` key of the same name address the same step, so a
    bare id merges into the one positional entry, even when a bare entry exists too, and a
    positional key absorbs the bare one, provided both address a step of `ids`; a stale key is left where it is.
    """
    if key.index is None:
        positional = [other for other in steps if other.index is not None and other.name == key.name
                      and (ids is None or _stale_key_reason(other, ids) is None)]
        if len(positional) == 1 and (ids is None or _stale_key_reason(key, ids) is None):
            return positional[0], steps[positional[0]]
    if key in steps:
        return key, steps[key]
    if ids is not None and _stale_key_reason(key, ids) is not None:
        return key, None
    if key.index is None:
        return key, None
    bare = StepKey(None, key.name)
    if ids is not None and _stale_key_reason(bare, ids) is not None:
        return key, None
    return key, steps.pop(bare, None)


def _merged_value(own: Value, contributed: Value) -> Value:
    """Mappings merge key by key; any other contributed value replaces."""
    if not isinstance(own, dict) or not isinstance(contributed, dict):
        return contributed
    merged = dict(own)
    for key, value in contributed.items():
        merged[key] = _merged_value(merged.get(key), value)
    return merged


def step_sidecar(sidecar: WicSidecar | None, index: int, name: str,
                 occurrences: int) -> WicSidecar | None:
    """The sidecar entry addressing step `index` called `name`: its `(index, name)` key,
    else its bare id when the id occurs once in the document. When both are present they
    merge, the positional key winning."""
    if sidecar is None:
        return None
    by_id = positional = None
    for key, child in sidecar.steps:
        if key.index == index and key.name == name:
            positional = child
        if key.index is None and key.name == name and occurrences == 1:
            by_id = child
    if positional is None or by_id is None:
        return positional or by_id
    return _merged_sidecar(by_id, positional)


def _stale_key_reason(key: StepKey, ids: Sequence[str]) -> str | None:
    """Why `key` addresses no step among `ids`, the step ids of one document; None if it does."""
    if key.index is None:
        count = ids.count(key.name)
        if count == 1:
            return None
        if count == 0:
            return f'no step is called {key.name!r}'
        return f'{key.name!r} names {count} steps; write (index, {key.name})'
    if not 1 <= key.index <= len(ids):
        noun = 'step' if len(ids) == 1 else 'steps'
        return f'there is no step {key.index}; the document has {len(ids)} {noun}'
    actual = ids[key.index - 1]
    if actual == key.name:
        return None
    return f'step {key.index} is {actual!r}; write ({key.index}, {actual})'


def graphviz_entry(sidecar: WicSidecar | None) -> GraphvizEntry:
    """`sidecar`'s `graphviz:` entry, or an empty one."""
    return sidecar.graphviz if sidecar is not None else GraphvizEntry()


def _report_stale_keys(sidecar: WicSidecar | None, document: Document, name: str,
                       reported: set[tuple[str, str]], diagnostics: Diagnostics) -> None:
    """Record, once each, a `wic068` note for every ``wic: steps:`` key and ``graphviz: ranksame:`` entry
    of `sidecar` that addresses no step of `document`. They are ignored, as they always were."""
    if sidecar is None:
        return
    ids = [step.id for step in document.steps]
    addresses = [('wic: steps:', 'key', key, child.span) for key, child in sidecar.steps]
    addresses += [('wic: graphviz: ranksame', 'entry', key, None) for key in graphviz_entry(sidecar).ranksame or ()]
    for where, noun, key, span in addresses:
        reason = _stale_key_reason(key, ids)
        if reason is None:
            continue
        at = span or sidecar.span
        message = f'{where} {noun} {key} addresses no step of {name!r}: {reason}. The {noun} is ignored.'
        seen = ((at or _CONTRIBUTION_SPAN).file, message)
        if seen not in reported:
            reported.add(seen)
            diagnostics.note(SophiosErrorCode.STALE_STEP_KEY, message, at)


def namespace_of(sidecar: WicSidecar | None) -> str:
    """The plugin namespace a ``wic:`` block declares, defaulting to global."""
    return str(dict(sidecar.entries).get('namespace', 'global')) if sidecar is not None else 'global'


def version_tag(document: Document | ToolDocument) -> str | None:
    """The `wic: lang_version:` `document` is tagged with, if it has one."""
    value = dict(document.sidecar.entries).get('lang_version') if document.sidecar is not None else None
    return None if value is None else str(value)


def _version(document: Document, selected: Document, inherited: str, diagnostics: Diagnostics) -> str:
    """The version `document` is read under as its `selected` implementation: its tag, else the `inherited` one;
    a body's own tag, never newer, comes first. Every body's tag must be a known version, selected or not."""
    version = _known_tag(document) or inherited
    for _name, body in document.sidecar.implementations if document.sidecar is not None else ():
        _known_tag(body)
    if selected is document:
        return version
    tag = _known_tag(selected)
    if tag is None:
        return version
    if (refusal := versions.call(version, tag, 'the implementation it selects')) is not None:
        diagnostics.error(SophiosErrorCode.LANG_VERSION_TOO_OLD, refusal, _sidecar_span(selected))
    return tag


def _known_tag(document: Document | ToolDocument) -> str | None:
    """`document`'s tag, which must be a known version; None when it has none."""
    tag = version_tag(document)
    if tag is None:
        return None
    return versions.known(tag, _sidecar_span(document))


def _sidecar_span(document: Document | ToolDocument) -> SourceSpan | None:
    """Where `document`'s `wic:` block is written, which holds its tag."""
    return document.sidecar.span if document.sidecar is not None else None


def check_tool_version(tool: ToolDocument, run_path: str, caller: str, *, at: SourceSpan | None,
                       diagnostics: Diagnostics) -> None:
    """Report a tool written in `.wic`, run at `at`, that a document of version `caller` cannot run. A tool is its
    tag, else its caller's version."""
    version = _known_tag(tool) or caller
    if (refusal := versions.says(version, Syntax.TOOL)) is not None:
        diagnostics.error(SophiosErrorCode.LANG_VERSION_TOO_OLD, refusal, tool.span)
    elif (refusal := versions.call(caller, version, run_path)) is not None:
        diagnostics.error(SophiosErrorCode.LANG_VERSION_TOO_OLD, refusal, at)


def _copy_diagnostics(target: Diagnostics, source: Iterable[Diagnostic]) -> None:
    for diagnostic in source:
        target._append(diagnostic)
