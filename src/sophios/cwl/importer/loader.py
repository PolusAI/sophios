"""The CWL loader: a CWL tool document read once, whole, by the standard's own classes.

It holds Sophios to the standard at import: the type names the importer reads, and the scatter methods, merges and
picks `lang` names, are the ones `cwl_utils` enumerates.
"""
from collections.abc import Mapping, Sequence
import enum
from pathlib import Path
from typing import Any, TypeAlias, TypeGuard

from cwl_utils.parser import cwl_v1_2 as _standard
import yaml

from ...lang.diagnostics import SophiosError
from ...lang.error_codes import SophiosErrorCode
from ...lang.nodes import Value
from ...lang.types import Merge, Pick, ScatterMethod
from .. import CWL_VERSION
from ..types import Name
from ...lang.wic_tool import listed


def _hold_to_the_standard(enum: type[enum.Enum], *standard: Sequence[str]) -> None:
    """Fail at import when `enum` has a member more or a member less than the standard's own enumerations."""
    symbols = {symbol for each in standard for symbol in each}
    if (values := {member.value for member in enum}) != symbols:
        raise TypeError(f"{enum.__name__} is not the CWL standard's: {sorted(values ^ symbols)}")


_hold_to_the_standard(Name, _standard.CWLTypeLoader.symbols, _standard.AnyLoader.symbols)
_hold_to_the_standard(ScatterMethod, _standard.ScatterMethodLoader.symbols)
_hold_to_the_standard(Merge, _standard.LinkMergeMethodLoader.symbols)
_hold_to_the_standard(Pick, _standard.PickValueMethodLoader.symbols)


#: What a tool document loads as: the standard's own classes.
Process: TypeAlias = _standard.CommandLineTool | _standard.Workflow | _standard.ExpressionTool | _standard.Operation

#: A port's type as the loader leaves it: a name, a schema of the standard's, or a union of them.
LoadedType: TypeAlias = str | _standard.Saveable | list['LoadedType']

#: By section, the place of each requirement or hint a document wrote, in its order: the vendor's class and plain
#: fields, or `None` for one its process holds.
Written: TypeAlias = dict[str, dict[str, tuple[str, dict[str, object]] | None]]


def _local(identifier: str) -> str:
    """A port's own name, without the document and the process the loader resolves its id against."""
    return identifier.rsplit('#', maxsplit=1)[-1].rsplit('/', maxsplit=1)[-1]


def _is_extension(item: Value) -> TypeGuard[dict[str, Any]]:
    """Whether a requirement or hint is a vendor's, such as `cwltool:CUDARequirement`: the standard's have no colon."""
    return isinstance(item, dict) and ':' in str(item.get('class'))


def separate_read_as_false(binding: Value) -> Value:
    """A binding that writes `separate: null` and no prefix, as cwltool reads it at run: `separate: false`, which it
    refuses. The loader reads null as unset, so the refusal would be lost."""
    if isinstance(binding, dict) and binding.get('separate', True) is None and binding.get('prefix') is None:
        return {**binding, 'separate': False}
    return binding


def loader_refusal(error: Exception) -> SophiosError:
    """The loader's own message for a tool it refuses, as one error."""
    return SophiosError.error(SophiosErrorCode.INVALID_TOOL, ' '.join(str(error).split()))


def load_process(document: dict[str, Value], run_path: str) -> tuple[Process, Written]:
    """A tool document read once, whole, into the standard's classes, with its ports in the order it wrote them and
    its vendor's requirements and hints set aside.

    Raises:
        SophiosError: `api004` with the loader's own message, for a document that is not a CWL process.
    """
    if not isinstance(document, dict):
        raise SophiosError.error(SophiosErrorCode.INVALID_TOOL, f'{run_path} is not a CWL mapping')
    # Read as the one version Sophios writes: a tool that states an older one is read alike.
    standard = {**document, 'cwlVersion': CWL_VERSION}
    written: Written = {section: {} for section in ('requirements', 'hints')}
    for section in ('requirements', 'hints', 'inputs', 'outputs'):
        if isinstance(document.get(section), (dict, list)):
            items = listed(document, section)
            kept = [item for _, item in items if not _is_extension(item)]
            if section == 'inputs':
                kept = [{**port, 'inputBinding': separate_read_as_false(port['inputBinding'])}
                        if isinstance(port, dict) and 'inputBinding' in port else port for port in kept]
            standard[section] = kept
            if section in written:
                written[section] = {
                    place: (item['class'], {key: value for key, value in item.items() if key != 'class'})
                    if _is_extension(item) else None for place, item in items}
    if isinstance(arguments := document.get('arguments'), list):
        standard['arguments'] = [separate_read_as_false(argument) for argument in arguments]
    # The real file URI lets relative `$include` / `$import` resolve beside the tool; no link check across files.
    base = Path(run_path).absolute().as_uri()
    try:
        loaded, _ = _standard.load_document_with_metadata(
            standard, base, _standard.LoadingOptions(fileuri=base, no_link_check=True))
    except _standard.ValidationException as error:
        raise loader_refusal(error) from error
    process: Process = loaded
    return process, written


def ports_named(loaded: list[Any]) -> dict[str, Any]:
    """A process's loaded ports by their own names."""
    return {_local(port.id): port for port in loaded}


def inherited(name: str, body: Mapping[str, object]) -> _standard.Saveable | dict[str, object]:
    """The requirement or hint `name` that a step or a workflow wrote, read as the standard's class, else as the
    loader leaves a class it does not know.

    Raises:
        SophiosError: `api004` with the loader's own message, for a body that is not that class.
    """
    cls = getattr(_standard, name, None)
    if not (isinstance(cls, type) and issubclass(cls, _standard.ProcessRequirement)):
        return {'class': name, **body}
    try:
        return cls.fromDoc({'class': name, **body}, 'file:///', _standard.LoadingOptions())
    except _standard.ValidationException as error:
        raise loader_refusal(error) from error


def canonical(type_: LoadedType) -> Value:
    """A loaded port type as `spell` writes one, so a tool's types and a workflow's read alike: a union
    is a list, an array `{type: array, items}`, and any other schema as the standard writes it."""
    match type_:
        case list():
            return [canonical(member) for member in type_]
        case _standard.CommandInputArraySchema() | _standard.CommandOutputArraySchema():
            return {'type': 'array', 'items': canonical(type_.items)}
        case str():
            return type_
    # An inline schema's name is the loader's `_:` id, no path: made relative, Windows reads `_:` as a drive.
    return type_.save(top=False, relative_uris=not str(getattr(type_, 'name', '')).startswith('_:'))


def fields_set(value: Any) -> list[str]:
    """The fields of a loaded object that were written, spelled as the standard spells them, then a vendor's as its
    document spelled them."""
    spelled = ((name, name + '_' if name in ('class', 'in', 'type') else name) for name in sorted(type(value).attrs))
    # The loader names an anonymous schema `_:<uuid>`, which no author wrote.
    standard = [name for name, attribute in spelled
                if (found := getattr(value, attribute)) is not None and not (name == 'name' and found.startswith('_:'))]
    namespaces = value.loadingOptions.namespaces or {}
    return [*standard, *(next((f'{prefix}:{name.removeprefix(uri)}' for prefix, uri in namespaces.items()
                               if name.startswith(uri)), name) for name in value.extension_fields)]


def read_tool(path: str) -> dict[str, Any]:
    """The process the tool file at `path` defines, read when a step first needs it.

    Raises:
        SophiosError: `wic001` for a file that is not YAML or cannot be read; see `tool_process` for the others.
    """
    try:
        document = yaml.safe_load(tool_text(path))
    except yaml.YAMLError as error:
        raise SophiosError.error(SophiosErrorCode.INVALID_YAML,
                                 f'The tool {path} is not valid YAML: {" ".join(str(error).split())}') from error
    return tool_process(document, path)


def tool_text(path: str) -> str:
    """The text of the tool file at `path`, in whatever language it is written.

    Raises:
        SophiosError: `wic001` for a file that cannot be read as UTF-8 text.
    """
    try:
        return Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as error:
        raise SophiosError.error(SophiosErrorCode.INVALID_YAML,
                                 f'The tool {path} cannot be read as UTF-8 text: {error}') from error


def tool_process(cwl: dict[str, Any], source: str) -> dict[str, Any]:
    """The process a tool document defines: the document itself, or its ``main`` if it is packed.

    A CWL runner runs a packed document through its ``main`` process and
    refuses one without; Sophios reads a tool the same way, once, where the
    document is loaded, so every reader of a tool's CWL sees one process.
    ``main`` is the ``$graph`` entry of that id, or the whole document when
    ``cwltool --pack`` packs a single tool (no ``$graph``, ``id: '#main'``).
    It is written out as a file of its own, so it takes the ``cwlVersion``,
    ``$namespaces`` and ``$schemas`` the packed document declares once at its
    top, and drops the ``id`` that placed it in the graph. A packer writes
    ``main``'s ports as ``#main/<port>``; they lose that prefix, so each port
    keeps the name it is bound by.

    Args:
        cwl (dict[str, Any]): A loaded CWL document.
        source (str): Where it came from, for the diagnostic.

    Raises:
        SophiosError: ``SUBWORKFLOW_INVALID`` for a ``$graph`` with no ``main``.
    """
    if not isinstance(cwl, dict):
        return cwl  # not a CWL document: cwltool refuses it at the step that runs it
    graph = cwl.get('$graph')
    if not isinstance(graph, list):
        return _as_main(cwl) if cwl.get('id') in ('main', '#main') else cwl
    processes = [entry for entry in graph if isinstance(entry, dict)]
    main = next((entry for entry in processes if entry.get('id') in ('main', '#main')), None)
    if main is None:
        ids = ', '.join(str(entry.get('id')) for entry in processes)
        raise SophiosError.error(
            SophiosErrorCode.SUBWORKFLOW_INVALID,
            f'{source} is a packed CWL document ($graph) with no main process; it holds: {ids}. '
            'CWL runs a packed document through its main, so name the process to run main, '
            'or unpack it into a file of its own')
    shared: dict[str, Any] = {key: cwl[key] for key in ('cwlVersion', '$namespaces', '$schemas') if key in cwl}
    return _as_main({**shared, **main})


def _as_main(process: dict[str, Any]) -> dict[str, Any]:
    """A packed ``main`` as a file of its own: without its ``id``, and its ports named as they are bound."""
    process = {key: value for key, value in process.items() if key != 'id'}
    for ports in ('inputs', 'outputs'):
        if isinstance(process.get(ports), list):
            process[ports] = [_without_main_prefix(port) for port in process[ports]]
    return process


def _without_main_prefix(port: Any) -> Any:
    """A port of a packed ``main`` with its ``id`` as ``<port>``, not ``#main/<port>`` or ``main/<port>``."""
    if isinstance(port, dict) and isinstance(port.get('id'), str):
        return {**port, 'id': port['id'].removeprefix('#').removeprefix('main/')}
    return port
