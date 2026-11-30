"""The table of CWL fields: what the CWL reader makes of each field, one row for each.

It is the CWL reader's: where the front door reads a CWL value, a field no node holds a value of is named in an
`ForeignItem` that carries the row's note and its kind, so a target answers it by its kind and looks nothing up.
Every row gives a field one of three states; a rejected one also a one-line note, which its refusal says.

LOWERED: a node holds its value, which a target writes.
COMPILE_TIME: Sophios uses it while compiling; no target writes it.
REJECTED: a foreign item of its kind, which a target that cannot write it refuses at the field.

`FIELDS` is keyed by the `cwl_utils.parser.cwl_v1_2` class whose fields each part classifies, or by
cwltool's extension class as a tool names it, such as `cwltool:CUDARequirement`.
"""
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Iterable, Mapping

from ...lang.sealed import ForeignItem, ForeignKind, Sealed
from ...lang.types import Array, PortDeclaration, Union

#: The dialect of what the CWL reader seals.
CWL: Final = 'cwl'


class State(StrEnum):
    """What the CWL reader makes of one field."""

    LOWERED = 'lowered'
    COMPILE_TIME = 'compile-time'
    REJECTED = 'rejected'


@dataclass(frozen=True, slots=True)
class Row:
    """One field's state; a rejected one says why, and names the kind of foreign item the field is."""

    state: State
    note: str = ''
    kind: ForeignKind = ForeignKind.TOOL_FEATURE


_R = State.REJECTED
_LOWERED: Final = Row(State.LOWERED)
_COMPILE_TIME: Final = Row(State.COMPILE_TIME)

_SECONDARY_FILES = Row(_R, 'secondaryFiles are not supported: stage each file as its own input')
_LOAD_LISTING = Row(_R, 'loadListing is not supported: a Directory is staged whole')
_ARRAY_NAME = Row(_R, "an array schema's name is not supported")

FIELDS: Final[Mapping[str, Mapping[str, Row]]] = MappingProxyType({
    'Workflow': MappingProxyType({
        'class': _LOWERED,
        'cwlVersion': _LOWERED,
        'doc': _COMPILE_TIME,
        'hints': _LOWERED,
        'id': _LOWERED,
        'inputs': _LOWERED,
        'intent': _COMPILE_TIME,
        'label': _COMPILE_TIME,
        'outputs': _LOWERED,
        'requirements': _LOWERED,
        'steps': _LOWERED,
    }),
    'WorkflowStep': MappingProxyType({
        'doc': _COMPILE_TIME,
        'hints': _LOWERED,
        'id': _LOWERED,
        'in': _LOWERED,
        'label': _COMPILE_TIME,
        'out': _LOWERED,
        'requirements': _LOWERED,
        'run': _LOWERED,
        'scatter': _LOWERED,
        'scatterMethod': _LOWERED,
        'when': _LOWERED,
    }),
    'WorkflowStepInput': MappingProxyType({
        'default': _LOWERED,
        'id': _LOWERED,
        'label': _COMPILE_TIME,
        'linkMerge': _LOWERED,
        'loadContents': Row(_R, "a step input's loadContents is not supported"),
        'loadListing': Row(_R, "a step input's loadListing is not supported"),
        'pickValue': _LOWERED,
        'source': _LOWERED,
        'valueFrom': Row(_R, "a step input's valueFrom is not supported",
                         ForeignKind.EXPRESSION),
    }),
    'WorkflowInputParameter': MappingProxyType({
        'default': _LOWERED,
        'doc': _COMPILE_TIME,
        'format': _COMPILE_TIME,
        'id': _LOWERED,
        'inputBinding': Row(_R, "a workflow input's inputBinding is not supported"),
        'label': _COMPILE_TIME,
        'loadContents': Row(_R, "a workflow input's loadContents is not supported"),
        'loadListing': _LOAD_LISTING,
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _COMPILE_TIME,
        'type': _LOWERED,
    }),
    'InputArraySchema': MappingProxyType({
        'doc': _COMPILE_TIME,
        'items': _LOWERED,
        'label': _COMPILE_TIME,
        'name': _ARRAY_NAME,
        'type': _LOWERED,
    }),
    'WorkflowOutputParameter': MappingProxyType({
        'doc': _COMPILE_TIME,
        'format': _COMPILE_TIME,
        'id': _LOWERED,
        'label': _COMPILE_TIME,
        'linkMerge': Row(_R, 'refused before any target (wic038): '
                             'a workflow output names one step output'),
        'outputSource': _LOWERED,
        'pickValue': Row(_R, 'refused before any target (wic038): '
                             'a workflow output names one step output'),
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _COMPILE_TIME,
        'type': _LOWERED,
    }),
    'OutputArraySchema': MappingProxyType({
        'doc': _COMPILE_TIME,
        'items': _LOWERED,
        'label': _COMPILE_TIME,
        'name': _ARRAY_NAME,
        'type': _LOWERED,
    }),
    'CommandLineTool': MappingProxyType({
        'arguments': _LOWERED,
        'baseCommand': _LOWERED,
        'class': _LOWERED,
        'cwlVersion': _LOWERED,
        'doc': _COMPILE_TIME,
        'hints': _LOWERED,
        'id': _LOWERED,
        'inputs': _LOWERED,
        'intent': _COMPILE_TIME,
        'label': _COMPILE_TIME,
        'outputs': _LOWERED,
        'permanentFailCodes': Row(_R, 'permanentFailCodes is not supported: '
                                      'a nonzero exit fails the task'),
        'requirements': _LOWERED,
        'stderr': _LOWERED,
        'stdin': _LOWERED,
        'stdout': _LOWERED,
        'successCodes': Row(_R, 'successCodes is not supported: a nonzero exit fails the task'),
        'temporaryFailCodes': Row(_R, 'temporaryFailCodes is not supported: '
                                      'a nonzero exit fails the task'),
    }),
    'CommandInputParameter': MappingProxyType({
        'default': _LOWERED,
        'doc': _COMPILE_TIME,
        'format': _COMPILE_TIME,
        'id': _LOWERED,
        'inputBinding': _LOWERED,
        'label': _COMPILE_TIME,
        'loadContents': Row(_R, "loadContents on an input is not supported: an input's contents would have to "
                                'become a value channel read at staging time'),
        'loadListing': _LOAD_LISTING,
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _COMPILE_TIME,
        'type': _LOWERED,
    }),
    'CommandInputArraySchema': MappingProxyType({
        'doc': _COMPILE_TIME,
        'inputBinding': Row(_R, 'per-item array element bindings are not supported: '
                                'bind the array as a whole'),
        'items': _LOWERED,
        'label': _COMPILE_TIME,
        'name': _ARRAY_NAME,
        'type': _LOWERED,
    }),
    'CommandLineBinding': MappingProxyType({
        'itemSeparator': Row(_R, 'itemSeparator is not supported: '
                                 'an array binding gives each element its own word'),
        'loadContents': Row(_R, "a binding's loadContents is not supported"),
        'position': _LOWERED,
        'prefix': _LOWERED,
        'separate': _LOWERED,
        'shellQuote': _LOWERED,
        'valueFrom': _LOWERED,
    }),
    'CommandOutputParameter': MappingProxyType({
        'doc': _COMPILE_TIME,
        'format': _COMPILE_TIME,
        'id': _LOWERED,
        'label': _COMPILE_TIME,
        'outputBinding': _LOWERED,
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _COMPILE_TIME,
        'type': _LOWERED,
    }),
    'CommandOutputBinding': MappingProxyType({
        'glob': _LOWERED,
        'loadContents': _LOWERED,
        'loadListing': _LOAD_LISTING,
        'outputEval': _LOWERED,
    }),
    'DockerRequirement': MappingProxyType({
        'class': _LOWERED,
        'dockerFile': Row(_R, 'dockerFile is not supported: use dockerPull'),
        'dockerImageId': _LOWERED,
        'dockerImport': Row(_R, 'dockerImport is not supported: use dockerPull'),
        'dockerLoad': Row(_R, 'dockerLoad is not supported: use dockerPull'),
        'dockerOutputDirectory': Row(_R, 'dockerOutputDirectory is not supported: '
                                         'a task writes to its work directory'),
        'dockerPull': _LOWERED,
    }),
    'EnvVarRequirement': MappingProxyType({
        'class': _LOWERED,
        'envDef': _LOWERED,
    }),
    'EnvironmentDef': MappingProxyType({
        'envName': _LOWERED,
        'envValue': _LOWERED,
    }),
    'InitialWorkDirRequirement': MappingProxyType({
        'class': _LOWERED,
        'listing': _LOWERED,
    }),
    'Dirent': MappingProxyType({
        'entry': _LOWERED,
        'entryname': _LOWERED,
        'writable': _LOWERED,
    }),
    'InlineJavascriptRequirement': MappingProxyType({
        'class': _LOWERED,
        'expressionLib': Row(_R, 'expressionLib is not supported: '
                                 'the safe JavaScript subset has no functions',
                                 ForeignKind.EXPRESSION),
    }),
    'MultipleInputFeatureRequirement': MappingProxyType({
        'class': _LOWERED,
    }),
    'NetworkAccess': MappingProxyType({
        'class': _COMPILE_TIME,
        'networkAccess': _COMPILE_TIME,
    }),
    'ResourceRequirement': MappingProxyType({
        'class': _LOWERED,
        'coresMax': _LOWERED,
        'coresMin': _LOWERED,
        'outdirMax': Row(_R, 'outdirMax is not supported'),
        'outdirMin': Row(_R, 'outdirMin is not supported'),
        'ramMax': _LOWERED,
        'ramMin': _LOWERED,
        'tmpdirMax': Row(_R, 'tmpdirMax is not supported'),
        'tmpdirMin': Row(_R, 'tmpdirMin is not supported'),
    }),
    'ScatterFeatureRequirement': MappingProxyType({
        'class': _LOWERED,
    }),
    'ShellCommandRequirement': MappingProxyType({
        'class': _LOWERED,
    }),
    'StepInputExpressionRequirement': MappingProxyType({
        'class': _LOWERED,
    }),
    'SubworkflowFeatureRequirement': MappingProxyType({
        'class': _LOWERED,
    }),
    'cwltool:CUDARequirement': MappingProxyType({
        'class': _LOWERED,
        'cudaComputeCapability': _LOWERED,
        'cudaDeviceCountMax': _LOWERED,
        'cudaDeviceCountMin': _LOWERED,
        'cudaVersionMin': _LOWERED,
    }),
})

_WORKFLOW_FEATURE = 'is a workflow requirement: declare it on the workflow'

#: The requirement and hint classes a CommandLineTool may name, any other
#: being rejected; and the feature classes, which a Workflow or a step
#: declares and its tools inherit as nothing. Every other class a workflow or
#: a step names is inherited by its tools, each judged as if the tool named it
#: A class that is not rejected has its fields in
#: `FIELDS`.
REQUIREMENT_CLASSES: Final[Mapping[str, Mapping[str, Row]]] = MappingProxyType({
    'CommandLineTool': MappingProxyType({
        'DockerRequirement': _LOWERED,
        'EnvVarRequirement': _LOWERED,
        'InitialWorkDirRequirement': _LOWERED,
        'InlineJavascriptRequirement': _LOWERED,
        'LoadListingRequirement': Row(_R, 'LoadListingRequirement is not supported: '
                                          'a Directory is staged whole'),
        'MultipleInputFeatureRequirement': Row(_R, f'MultipleInputFeatureRequirement {_WORKFLOW_FEATURE}'),
        'NetworkAccess': _COMPILE_TIME,
        'ResourceRequirement': _LOWERED,
        'ScatterFeatureRequirement': Row(_R, f'ScatterFeatureRequirement {_WORKFLOW_FEATURE}'),
        'ShellCommandRequirement': _LOWERED,
        'SoftwareRequirement': Row(_R, 'SoftwareRequirement is not supported: '
                                       'use DockerRequirement'),
        'SubworkflowFeatureRequirement': Row(_R, f'SubworkflowFeatureRequirement {_WORKFLOW_FEATURE}'),
        'cwltool:CUDARequirement': _LOWERED,
    }),
    'Workflow': MappingProxyType({
        'MultipleInputFeatureRequirement': _LOWERED,
        'ScatterFeatureRequirement': _LOWERED,
        'StepInputExpressionRequirement': _LOWERED,
        'SubworkflowFeatureRequirement': _LOWERED,
    }),
})


def consumed(rows: Mapping[str, Row]) -> frozenset[str]:
    """The names a row lowers or uses at compile time: every one but the rejected."""
    return frozenset(name for name, row in rows.items() if row.state is not State.REJECTED)


#: Keys a compiled CWL document carries beside its class's fields, and the one Sophios adds.
_DOCUMENT_KEYS: Final = frozenset({'$namespaces', '$schemas', 'sophios:lang_version'})


def sealed(items: Iterable[ForeignItem]) -> Sealed:
    """What a CWL node writes that no node holds, as its items; its source is the node's own."""
    return Sealed(CWL, (), tuple(items))


def _refusal(owner: str, name: str, rows: Mapping[str, Row], otherwise: str) -> ForeignItem:
    """The item for the field `name` of `owner`: its row's note and kind, or the note `otherwise` and a tool feature
    where the table rejects no row of it."""
    row = rows.get(name)
    if row is not None and row.state is State.REJECTED:
        return ForeignItem(row.kind, name, owner, row.note)
    return ForeignItem(ForeignKind.TOOL_FEATURE, name, owner, otherwise)


def unread(owner: str, names: Iterable[str]) -> tuple[ForeignItem, ...]:
    """The fields among `names`, written in a CWL `owner`, that earn a refusal: each one its table rejects or holds no
    row of, by name; a class the table has no fields of earns none."""
    rows = FIELDS.get(owner)
    if rows is None:
        return ()
    kept = consumed(rows) | (_DOCUMENT_KEYS if owner == 'Workflow' else frozenset())
    return tuple(
        _refusal(owner, name, rows, f'{name} is a field no node holds')
        for name in sorted(set(names) - kept))


def invalid_section(owner: str, section: str) -> ForeignItem:
    """The item for a `requirements` or `hints` of `owner` that is neither a mapping nor a list."""
    return ForeignItem(ForeignKind.TOOL_FEATURE, section, owner, f'CWL {owner} {section} must be a mapping or list')


def refused_class(name: str) -> ForeignItem | None:
    """The item for a requirement or hint of the class `name` on a tool, or None where the table lowers it."""
    rows = REQUIREMENT_CLASSES['CommandLineTool']
    if name in consumed(rows):
        return None
    return _refusal('CommandLineTool', name, rows, f'{name} is a requirement no node holds')


def _schemas(declaration: PortDeclaration, owner: str) -> Sealed:
    """The refusals of what each array of a port's type (or of its members) writes beside `type` and `items`."""
    type_ = declaration.type
    places = [((index,), member) for index, member in enumerate(type_.members)] if isinstance(type_, Union) \
        else [((), type_)]
    return sealed(item for path, member in places if isinstance(member, Array)
                  for item in unread(owner, [each.key for each in declaration.unread
                                             if each.path == path and each.key is not None]))


def refused_port(declaration: PortDeclaration, *, output: bool) -> PortDeclaration:
    """`declaration`, a port a tool or a workflow boundary declares, with the refusal of each field it passes through
    and of each array schema's fields beside `type` and `items`."""
    owner = 'WorkflowOutputParameter' if output else 'WorkflowInputParameter'
    return replace(declaration, sealed=sealed(unread(owner, (name for name, _ in declaration.passthrough))),
                   schemas=_schemas(declaration, 'OutputArraySchema' if output else 'InputArraySchema'))
