"""The table of CWL fields: what a target that cannot read a field does with it, one row for each.

It is the CWL reader's: where the front door reads a CWL value, a field no node holds a value of is named in an
`UnreadField` item that carries the refusal the table gives it, so a target refuses it by what the item says and
looks nothing up. Every row gives a field one of the three states of the design's closed-world contract
(design_docs/sophios_nextflow_backend.md §3) and a one-line note.

LOWERED: the Nextflow target lowers it.
COMPILE_TIME: Sophios uses it while compiling; the Nextflow output carries nothing for it.
REJECTED: a finding at the field, whose message is the row's note, and no artifacts.

`FIELDS` is keyed by the `cwl_utils.parser.cwl_v1_2` class whose fields each part classifies, or by
cwltool's extension class as a tool names it, such as `cwltool:CUDARequirement`.
docs/nextflow.md renders this table (docs/conf.py). `tests/core/nextflow/test_support_table.py`
holds `FIELDS` to the fields cwl_utils or cwltool declares and to Sophios's own `SUPPORT_MATRIX`.
"""
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Iterable, Mapping

from .error_codes import SophiosErrorCode
from .unread import ForeignKind, UnreadField


class State(StrEnum):
    """What the Nextflow backend does with one field."""

    LOWERED = 'lowered'
    COMPILE_TIME = 'compile-time'
    REJECTED = 'rejected'


@dataclass(frozen=True, slots=True)
class Row:
    """One field's state and what it means for that field; a rejected one names the code a refusal of it carries
    and the kind of foreign item the field is."""

    state: State
    note: str
    code: SophiosErrorCode | None = None
    kind: ForeignKind = ForeignKind.TOOL_FEATURE

    def __post_init__(self) -> None:
        if (self.state is State.REJECTED) != (self.code is not None):
            raise ValueError(f'a row has a code exactly when it is rejected: {self}')


_L, _C, _R = State.LOWERED, State.COMPILE_TIME, State.REJECTED
_E = SophiosErrorCode

_DOC = Row(_C, 'documentation')
_INTENT = Row(_C, 'documentation: an ontology term for what it is for')
_FORMAT = Row(_C, 'read by EDAM inference')
_STREAMABLE = Row(_C, 'a hint to the runner; a task reads a staged file')
_SECONDARY_FILES = Row(_R, 'secondaryFiles are not supported: stage each file as its own input', _E.NF_SECONDARY_FILES)
_LOAD_LISTING = Row(_R, 'loadListing is not supported: a Directory is staged whole', _E.NF_LOAD_LISTING)
_ARRAY_TYPE = Row(_L, '`array`')
_ARRAY_ITEMS = Row(_L, 'the element type: one the parameter could declare itself, not an array')
_ARRAY_NAME = Row(_R, "an array schema's name is not supported", _E.NF_TYPE)

_INHERITED = Row(_L, 'inherited by each tool step inside, as cwltool gives them to its tool; see the requirement '
                 'classes')

FIELDS: Final[Mapping[str, Mapping[str, Row]]] = MappingProxyType({
    'Workflow': MappingProxyType({
        'class': Row(_L, '`Workflow`'),
        'cwlVersion': Row(_L, '`v1.2`, whose semantics the lowering follows'),
        'doc': _DOC,
        'hints': _INHERITED,
        'id': Row(_L, 'names the Nextflow workflow'),
        'inputs': Row(_L, 'workflow parameters'),
        'intent': _INTENT,
        'label': _DOC,
        'outputs': Row(_L, 'workflow emits'),
        'requirements': _INHERITED,
        'steps': Row(_L, "one process per tool step; a nested workflow's steps are inlined"),
    }),
    'WorkflowStep': MappingProxyType({
        'doc': _DOC,
        'hints': Row(_L, "inherited by the step's tool, or by each tool step of its workflow; see the "
                         'requirement classes'),
        'id': Row(_L, 'names the process'),
        'in': Row(_L, "the process's input channels"),
        'label': _DOC,
        'out': Row(_L, "the process's emits"),
        'requirements': Row(_L, "inherited by the step's tool, or by each tool step of its workflow; see the "
                                'requirement classes'),
        'run': Row(_L, 'a `CommandLineTool`, or a nested workflow, inlined'),
        'scatter': Row(_L, 'one task per invocation, indexed so a gather keeps order'),
        'scatterMethod': Row(_L, '`dotproduct`, `flat_crossproduct` or `nested_crossproduct`'),
        'when': Row(_L, 'the safe JavaScript subset, evaluated per invocation'),
    }),
    'WorkflowStepInput': MappingProxyType({
        'default': Row(_L, 'a string, int, float or boolean: the value when there is no source, or in place of a '
                           'null source'),
        'id': Row(_L, 'the process input it feeds: a tool input, or one the tool does not declare, a `val` input '
                      "after the tool's own; such an input fed only by workflow inputs and read by neither `when` "
                      'nor `scatter` is left out'),
        'label': _DOC,
        'linkMerge': Row(_L, 'joins the sources in order, `merge_nested` or `merge_flattened`'),
        'loadContents': Row(_R, "a step input's loadContents is not supported", _E.NF_LOAD_CONTENTS),
        'loadListing': Row(_R, "a step input's loadListing is not supported", _E.NF_LOAD_LISTING),
        'pickValue': Row(_L, '`first_non_null`, `the_only_non_null` or `all_non_null`, over the joined sources'),
        'source': Row(_L, 'workflow inputs and step outputs, each one value'),
        'valueFrom': Row(_R, "a step input's valueFrom is not supported", _E.NF_STEP_INPUT_VALUE_FROM,
                         ForeignKind.EXPRESSION),
    }),
    'WorkflowInputParameter': MappingProxyType({
        'default': Row(_L, "the parameter's value when none is given; on a nested workflow's input it is rejected"),
        'doc': _DOC,
        'format': _FORMAT,
        'id': Row(_L, 'names the parameter'),
        'inputBinding': Row(_R, "a workflow input's inputBinding is not supported", _E.NF_WORKFLOW_INPUT_BINDING),
        'label': _DOC,
        'loadContents': Row(_R, "a workflow input's loadContents is not supported", _E.NF_LOAD_CONTENTS),
        'loadListing': _LOAD_LISTING,
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _STREAMABLE,
        'type': Row(_L, "the parameter's channel, `path` for `File` and `Directory` and `val` otherwise, "
                    'and the type its value is checked against when the pipeline starts'),
    }),
    'InputArraySchema': MappingProxyType({
        'doc': _DOC,
        'items': _ARRAY_ITEMS,
        'label': _DOC,
        'name': _ARRAY_NAME,
        'type': _ARRAY_TYPE,
    }),
    'WorkflowOutputParameter': MappingProxyType({
        'doc': _DOC,
        'format': _FORMAT,
        'id': Row(_L, 'names the emit'),
        'label': _DOC,
        'linkMerge': Row(_R, 'refused before any target (wic038): '
                             'a workflow output names one step output', _E.STEP_INPUT_RECORD),
        'outputSource': Row(_L, 'one step output'),
        'pickValue': Row(_R, 'refused before any target (wic038): '
                             'a workflow output names one step output', _E.STEP_INPUT_RECORD),
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _STREAMABLE,
        'type': Row(_L, "the emitted value's type"),
    }),
    'OutputArraySchema': MappingProxyType({
        'doc': _DOC,
        'items': _ARRAY_ITEMS,
        'label': _DOC,
        'name': _ARRAY_NAME,
        'type': _ARRAY_TYPE,
    }),
    'CommandLineTool': MappingProxyType({
        'arguments': Row(_L, 'command tokens, ordered as CWL orders them'),
        'baseCommand': Row(_L, 'the first command tokens, as literal text'),
        'class': Row(_L, '`CommandLineTool`; any other class is rejected'),
        'cwlVersion': Row(_L, '`v1.2`, whose semantics the lowering follows'),
        'doc': _DOC,
        'hints': Row(_L, 'read as requirements; see the tool requirement classes'),
        'id': Row(_L, 'names the tool in diagnostics'),
        'inputs': Row(_L, "the process's inputs"),
        'intent': _INTENT,
        'label': _DOC,
        'outputs': Row(_L, "the process's outputs"),
        'permanentFailCodes': Row(_R, 'permanentFailCodes is not supported: '
                                      'a nonzero exit fails the task', _E.NF_EXIT_CODES),
        'requirements': Row(_L, 'see the tool requirement classes'),
        'stderr': Row(_L, "the script's stderr redirection"),
        'stdin': Row(_L, "the script's stdin redirection"),
        'stdout': Row(_L, "the script's stdout redirection"),
        'successCodes': Row(_R, 'successCodes is not supported: a nonzero exit fails the task', _E.NF_EXIT_CODES),
        'temporaryFailCodes': Row(_R, 'temporaryFailCodes is not supported: '
                                      'a nonzero exit fails the task', _E.NF_EXIT_CODES),
    }),
    'CommandInputParameter': MappingProxyType({
        'default': Row(_L, 'a workflow parameter for an input no step input binds'),
        'doc': _DOC,
        'format': _FORMAT,
        'id': Row(_L, 'names the port'),
        'inputBinding': Row(_L, "command tokens; a `boolean` array's is rejected"),
        'label': _DOC,
        'loadContents': Row(_R, "loadContents on an input is not supported: an input's contents would have to "
                                'become a value channel read at staging time', _E.NF_LOAD_CONTENTS),
        'loadListing': _LOAD_LISTING,
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _STREAMABLE,
        'type': Row(_L, "the port's qualifier: `path` for `File` and `Directory`, "
                    '`val` for `int`, `float`, `string` and `boolean`'),
    }),
    'CommandInputArraySchema': MappingProxyType({
        'doc': _DOC,
        'inputBinding': Row(_R, 'per-item array element bindings are not supported: '
                                'bind the array as a whole', _E.NF_ARRAY_BINDING),
        'items': _ARRAY_ITEMS,
        'label': _DOC,
        'name': _ARRAY_NAME,
        'type': _ARRAY_TYPE,
    }),
    'CommandLineBinding': MappingProxyType({
        'itemSeparator': Row(_R, 'itemSeparator is not supported: '
                                 'an array binding gives each element its own word', _E.NF_ARRAY_BINDING),
        'loadContents': Row(_R, "a binding's loadContents is not supported", _E.NF_LOAD_CONTENTS),
        'position': Row(_L, 'orders the tokens'),
        'prefix': Row(_L, "literal text before the value, or a `boolean`'s flag"),
        'separate': Row(_L, '`false` joins the prefix and the value into one word'),
        'shellQuote': Row(_L, '`false` only on literal text with no `$` under `ShellCommandRequirement`'),
        'valueFrom': Row(_L, 'literal text or `$(inputs.<name>)`, and on a `boolean` only its bare '
                             'self-reference; a computed `valueFrom` is rejected'),
    }),
    'CommandOutputParameter': MappingProxyType({
        'doc': _DOC,
        'format': _FORMAT,
        'id': Row(_L, 'names the emit'),
        'label': _DOC,
        'outputBinding': Row(_L, "the output's capture"),
        'secondaryFiles': _SECONDARY_FILES,
        'streamable': _STREAMABLE,
        'type': Row(_L, '`File` or `Directory` by glob, or `string` by file-text capture'),
    }),
    'CommandOutputBinding': MappingProxyType({
        'glob': Row(_L, 'a path glob of literal text and input references'),
        'loadContents': Row(_L, 'file-text capture, beside `outputEval: $(self[0].contents)`'),
        'loadListing': _LOAD_LISTING,
        'outputEval': Row(_L, '`$(self[0])`, or `$(self[0].contents)` beside `loadContents`, over a literal glob'),
    }),
    'DockerRequirement': MappingProxyType({
        'class': Row(_L, "the `container` directive; the command runs after the image's ENTRYPOINT, and a tool "
                         'without one runs on the host'),
        'dockerFile': Row(_R, 'dockerFile is not supported: use dockerPull', _E.NF_DOCKER),
        'dockerImageId': Row(_L, 'the image'),
        'dockerImport': Row(_R, 'dockerImport is not supported: use dockerPull', _E.NF_DOCKER),
        'dockerLoad': Row(_R, 'dockerLoad is not supported: use dockerPull', _E.NF_DOCKER),
        'dockerOutputDirectory': Row(_R, 'dockerOutputDirectory is not supported: '
                                         'a task writes to its work directory', _E.NF_DOCKER),
        'dockerPull': Row(_L, 'the image'),
    }),
    'EnvVarRequirement': MappingProxyType({
        'class': Row(_L, 'each variable is exported before the command'),
        'envDef': Row(_L, 'the variables, in list or map form'),
    }),
    'EnvironmentDef': MappingProxyType({
        'envName': Row(_L, 'a shell variable name'),
        'envValue': Row(_L, 'literal text, or exactly `$(inputs.<name>)` of a `string` input'),
    }),
    'InitialWorkDirRequirement': MappingProxyType({
        'class': Row(_L, 'the task makes each entry before the command runs'),
        'listing': Row(_L, 'entries naming one `File` or `Directory` input, under its basename or a literal name; '
                           'a symlink, or a copy when `writable: true`'),
    }),
    'Dirent': MappingProxyType({
        'entry': Row(_L, '`$(inputs.<name>)` of one `File` or `Directory` input'),
        'entryname': Row(_L, "the input's own basename, or literal text"),
        'writable': Row(_L, 'a literal boolean: a copy when `true`, a symlink otherwise'),
    }),
    'InlineJavascriptRequirement': MappingProxyType({
        'class': Row(_L, 'a declaration only; each expression is judged where it appears'),
        'expressionLib': Row(_R, 'expressionLib is not supported: '
                                 'the safe JavaScript subset has no functions', _E.NF_EXPRESSION,
                                 ForeignKind.EXPRESSION),
    }),
    'MultipleInputFeatureRequirement': MappingProxyType({
        'class': Row(_L, 'a declaration only; each step input is joined where it is bound'),
    }),
    'NetworkAccess': MappingProxyType({
        'class': Row(_C, 'a Nextflow task has network access'),
        'networkAccess': Row(_C, 'the literal `true` only; any other value is rejected'),
    }),
    'ResourceRequirement': MappingProxyType({
        'class': Row(_L, 'the `cpus` and `memory` directives'),
        'coresMax': Row(_L, '`cpus`, when `coresMin` is absent; a whole number'),
        'coresMin': Row(_L, '`cpus`; a whole number'),
        'outdirMax': Row(_R, 'outdirMax is not supported', _E.NF_RESOURCE),
        'outdirMin': Row(_R, 'outdirMin is not supported', _E.NF_RESOURCE),
        'ramMax': Row(_L, '`memory`, when `ramMin` is absent'),
        'ramMin': Row(_L, '`memory`'),
        'tmpdirMax': Row(_R, 'tmpdirMax is not supported', _E.NF_RESOURCE),
        'tmpdirMin': Row(_R, 'tmpdirMin is not supported', _E.NF_RESOURCE),
    }),
    'ScatterFeatureRequirement': MappingProxyType({
        'class': Row(_L, 'a declaration only; each scatter is lowered at its step'),
    }),
    'ShellCommandRequirement': MappingProxyType({
        'class': Row(_L, 'admits `shellQuote: false` on literal text; not beside a `DockerRequirement`'),
    }),
    'StepInputExpressionRequirement': MappingProxyType({
        'class': Row(_L, "a declaration only; a step input's valueFrom is rejected"),
    }),
    'SubworkflowFeatureRequirement': MappingProxyType({
        'class': Row(_L, 'a declaration only; each nested workflow is inlined'),
    }),
    'cwltool:CUDARequirement': MappingProxyType({
        'class': Row(_L, 'the `accelerator` directive; 1 GPU when neither count is given'),
        'cudaComputeCapability': Row(_L, 'in the `ext` directive, which the pipeline does not check; note `wic046`'),
        'cudaDeviceCountMax': Row(_L, 'the `accelerator` count when `cudaDeviceCountMin` is absent; a whole number'),
        'cudaDeviceCountMin': Row(_L, 'the `accelerator` count; a whole number'),
        'cudaVersionMin': Row(_L, 'in the `ext` directive, which the pipeline does not check; note `wic046`'),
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
        'DockerRequirement': Row(_L, 'the `container` directive'),
        'EnvVarRequirement': Row(_L, 'variables exported before the command'),
        'InitialWorkDirRequirement': Row(_L, 'entries the task makes before the command runs'),
        'InlineJavascriptRequirement': Row(_L, 'a declaration only'),
        'LoadListingRequirement': Row(_R, 'LoadListingRequirement is not supported: '
                                          'a Directory is staged whole', _E.NF_LOAD_LISTING),
        'MultipleInputFeatureRequirement': Row(_R, f'MultipleInputFeatureRequirement {_WORKFLOW_FEATURE}',
                                               _E.NF_REQUIREMENT),
        'NetworkAccess': Row(_C, '`networkAccess: true` only'),
        'ResourceRequirement': Row(_L, 'the `cpus` and `memory` directives'),
        'ScatterFeatureRequirement': Row(_R, f'ScatterFeatureRequirement {_WORKFLOW_FEATURE}', _E.NF_REQUIREMENT),
        'ShellCommandRequirement': Row(_L, 'admits `shellQuote: false` on literal text'),
        'SoftwareRequirement': Row(_R, 'SoftwareRequirement is not supported: '
                                       'use DockerRequirement', _E.NF_REQUIREMENT),
        'SubworkflowFeatureRequirement': Row(_R, f'SubworkflowFeatureRequirement {_WORKFLOW_FEATURE}',
                                             _E.NF_REQUIREMENT),
        'cwltool:CUDARequirement': Row(_L, 'the `accelerator` directive'),
    }),
    'Workflow': MappingProxyType({
        'MultipleInputFeatureRequirement': Row(_L, 'a declaration only'),
        'ScatterFeatureRequirement': Row(_L, 'a declaration only'),
        'StepInputExpressionRequirement': Row(_L, "a declaration only; a step input's valueFrom is rejected"),
        'SubworkflowFeatureRequirement': Row(_L, 'a declaration only'),
    }),
})


def consumed(rows: Mapping[str, Row]) -> frozenset[str]:
    """The names a row lowers or uses at compile time: every one but the rejected."""
    return frozenset(name for name, row in rows.items() if row.state is not State.REJECTED)


#: Keys a compiled CWL document carries beside its class's fields, and the one Sophios adds.
_DOCUMENT_KEYS: Final = frozenset({'$namespaces', '$schemas', 'sophios:lang_version'})


def _refusal(owner: str, name: str, rows: Mapping[str, Row], otherwise: tuple[SophiosErrorCode, str]) -> UnreadField:
    """The item for the field `name` of `owner`: its row's code, note and kind, or `otherwise` and a tool feature
    where the row has none."""
    row = rows.get(name)
    if row is not None and row.code is not None:
        return UnreadField(name, owner, row.code, row.note, row.kind)
    code, note = otherwise
    return UnreadField(name, owner, code, note, ForeignKind.TOOL_FEATURE)


def unread(owner: str, names: Iterable[str]) -> tuple[UnreadField, ...]:
    """The fields among `names`, written in a CWL `owner`, that earn a refusal: each one its table rejects or holds no
    row of, by name; a class the table has no fields of earns none."""
    rows = FIELDS.get(owner)
    if rows is None:
        return ()
    kept = consumed(rows) | (_DOCUMENT_KEYS if owner == 'Workflow' else frozenset())
    return tuple(
        _refusal(owner, name, rows, (SophiosErrorCode.NF_FIELD, f'{name} is not consumed by the Nextflow lowering'))
        for name in sorted(set(names) - kept))


def invalid_section(owner: str, section: str) -> UnreadField:
    """The item for a `requirements` or `hints` of `owner` that is neither a mapping nor a list."""
    return UnreadField(section, owner, SophiosErrorCode.NF_INVALID_CWL,
                       f'CWL {owner} {section} must be a mapping or list', ForeignKind.TOOL_FEATURE)


def refused_class(name: str) -> UnreadField | None:
    """The item for a requirement or hint of the class `name` on a tool, or None where the table lowers it."""
    rows = REQUIREMENT_CLASSES['CommandLineTool']
    if name in consumed(rows):
        return None
    return _refusal('CommandLineTool', name, rows,
                    (SophiosErrorCode.NF_REQUIREMENT, f'{name} is not supported by the Nextflow target'))


_PERMANENT_PROJECTION_REASON = (
    "a produced file's directory under this backend is the Nextflow task work "
    "directory, which Nextflow owns, may relocate, and may clean up; it is never the "
    "directory the CWL author described, so this projection is refused rather than "
    "deferred"
)

#: By the text of an `outputEval`, why the Nextflow target refuses it by name rather than as a form it has no row for.
OUTPUT_EVAL_REFUSALS: Final[Mapping[str, str]] = MappingProxyType({
    '$(self[0].dirname)': _PERMANENT_PROJECTION_REASON,
    '$(self[0].path)': _PERMANENT_PROJECTION_REASON,
    '$(self[0].location)': 'a CWL location is a URI whose scheme the executable model does not represent',
    '$(self[0].checksum)': 'computing a checksum is computation, not a projection',
    '$(self[0].secondaryFiles)': 'secondary files have no approved lowering',
    '$(self[0].format)': 'output format annotations have no approved lowering',
})
