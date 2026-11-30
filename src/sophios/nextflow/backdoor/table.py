"""The Nextflow back door's table: what a Nextflow pipeline makes of each construct of the resolved view.

A construct this table lowers yields the pieces `assemble` writes; one it refuses carries its code and fix. The
environment and the staging a tool asks for are its command's, which its process runs before the command.
"""
import json
import math
import posixpath
from typing import Final
from urllib.parse import urlsplit

from ...ir.backdoor import BackDoor, Pieces, Refuse, Refusals
from ...ir.resolved import (
    Entry, InputRef, OutputRef, ResolvedStep, ResolvedWorkflow, StepInput, WorkflowInput, WorkflowOutput,
)
from ...lang.diagnostics import Diagnostic, Severity
from ...lang.error_codes import SophiosErrorCode
from ...lang.nodes import Value
from ...lang.tools import Accelerator, Computed, Container, Need, Network, Resources as Asked, ToolNode
from ...lang.types import (
    Array, Atom, Enum, Merge, Other, Pick, Type, TypeRelation, Union, Unknown, lists, optional, relation, without_null,
    written_type,
)
from ...lang.values import FileKind, FileValue, Location
from . import groovy
from .pieces import Carried, Gpus, Image, Note, Param, Piece, Publish, Resources
from .process import command
from .typed import fits, holds, unchecked


def _refused(code: SophiosErrorCode, message: str) -> Refusals:
    return Refusals((Diagnostic(Severity.ERROR, code, message, fix=code.explanation.fix),))


def _error(code: SophiosErrorCode, message: str) -> Diagnostic:
    return Diagnostic(Severity.ERROR, code, message, fix=code.explanation.fix)


def _nothing(node: object) -> Pieces[Piece]:
    """A construct the pipeline needs nothing written for."""
    return ()


def _unheld(value: Value) -> str | None:
    """Why the parameters, which hold a File or Directory as its one path and a float as its Python text, cannot hold
    `value` as cwltool reads it; None when they can."""
    match value:
        case FileValue(location=None):
            return 'a File or Directory is nowhere'
        case FileValue(location=Location(uri=True, text=text)) if urlsplit(text).scheme not in ('', 'file'):
            return f'a File or Directory is at {text}, a URI the pipeline would hand Nextflow to fetch'
        case FileValue(kind=FileKind.FILE, companions=companions) if companions:
            return 'a File has secondaryFiles, which its path alone would not stage'
        case FileValue():
            return _unread_field(value)
        case float() if not groovy.written_alike(value):
            return f'the float {value} has an exponent or is not finite, which cwltool writes otherwise'
        case list():
            items = value
        case dict():
            items = list(value.values())
        case _:
            items = []
    for item in items:
        reason = _unheld(item)
        if reason is not None:
            return reason
    return None


#: The fields of a File or Directory that say what its path says, or nothing a task sees.
_OF_ITS_PATH: Final = frozenset({'path', 'basename', 'nameroot', 'nameext', 'dirname', 'size', 'checksum'})


def _unread_field(value: FileValue) -> str | None:
    """Why a field of a File or Directory would be lost with all but its path; None when none would."""
    place = groovy.place(value) or ''
    for key, item in value.written:
        if key not in _OF_ITS_PATH:
            return f'a File or Directory says {key}, which the task would not have'
        if key == 'basename' and item != posixpath.basename(place.rstrip('/')):
            return f'a File or Directory is named {item}, and the task would stage it under the name of its path'
    return None


def _carried(type_: Type) -> Carried:
    """How a value of `type_` reaches a process: a File or Directory as one path, a list of them as paths."""
    inner = without_null(type_)[0]
    if inner in (Atom.FILE, Atom.DIRECTORY):
        return Carried.PATH
    if isinstance(inner, Array) and without_null(inner.items or Atom.ANY)[0] in (Atom.FILE, Atom.DIRECTORY):
        return Carried.PATHS
    return Carried.VALUE


def _workflow_input(given: WorkflowInput) -> Pieces[Piece] | Refusals:
    """The parameter of a workflow input: its value, else its default; a required one with neither, or one whose
    value is not of its type, as cwltool rejects it, is refused."""
    value = given.value if given.has_value else None
    if value is None and given.declaration.has_default:
        value = given.declaration.default
    if value is None and not optional(given.declaration.type):
        return _refused(SophiosErrorCode.NF_INPUT_WITHOUT_VALUE, f'workflow input {given.name} has no value')
    if value is None and lists(given.declaration.type):
        return _refused(SophiosErrorCode.NF_ABSENT_OPTIONAL,
                        f'workflow input {given.name} is a list with no value, which the pipeline holds as an empty one')
    unheld = _unheld(value)
    if unheld is not None:
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'workflow input {given.name}: {unheld}')
    if value is not None and not holds(given.declaration.type, value):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'workflow input {given.name}: its value is not of its type')
    carried = _carried(given.declaration.type)
    if carried is Carried.VALUE and _has_file(value):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'workflow input {given.name}: {_UNCARRIED}')
    return (Param(value, carried),)


#: Why a File or Directory in a value of another type than File, Directory or a list of them is refused.
_UNCARRIED: Final = 'a File or Directory in a value that is not one, or a list of them, which the pipeline holds as text'


def _has_file(value: Value) -> bool:
    """Whether `value` holds a File or Directory."""
    match value:
        case FileValue():
            return True
        case list():
            return any(_has_file(item) for item in value)
        case dict():
            return any(_has_file(item) for item in value.values())
    return False


def _depth(type_: Type) -> int:
    """The list levels of `type_`, outermost first, through each `null` it allows."""
    inner = without_null(type_)[0]
    if isinstance(inner, Array):
        return 1 + _depth(inner.items or Atom.ANY)
    return 0


def _workflow_output(output: WorkflowOutput) -> Pieces[Piece] | Refusals:
    """What a workflow output publishes: its source's value, its floats and doubles numbers again where a parameter,
    which holds each as its text, gives them; a type whose values the pipeline does not publish as cwltool does is
    refused."""
    source = output.output_source
    if not isinstance(source, (InputRef, OutputRef)):
        return _refused(SophiosErrorCode.NF_OUTPUT_WITHOUT_SOURCE, f'workflow output {output.name} names no source')
    declared = output.declaration.type
    floats = _floats(declared)
    if floats is None:
        return _refused(SophiosErrorCode.NF_OUTPUT_TYPE,
                        f'workflow output {output.name} is of type {written_type(declared)}')
    given = output.source_type
    if relation(given, declared) is TypeRelation.DISJOINT or unchecked(given, declared):
        return _refused(SophiosErrorCode.NF_OUTPUT_TYPE, f'workflow output {output.name} is of type '
                        f'{written_type(declared)}, and its source gives {written_type(given)}')
    return (Publish(_depth(declared), floats),)


def _floats(type_: Type) -> bool | None:
    """Whether a published value of `type_` holds floats, which a parameter gives as text; None for a type the
    pipeline does not publish as cwltool does: Any, a record, or a union of a float and a string."""
    match type_:
        case Atom.FLOAT | Atom.DOUBLE:
            return True
        case Atom.NULL | Atom.BOOLEAN | Atom.INT | Atom.LONG | Atom.STRING | Atom.FILE | Atom.DIRECTORY | Enum():
            return False
        case Array(items=items) if items is not None:
            return _floats(items)
        case Union(members=members):
            each = [_floats(member) for member in members]
            if None in each:
                return None
            if any(each) and any(_textual(member) for member in members):
                return None
            return any(each)
    return None


def _textual(type_: Type) -> bool:
    """Whether a value of `type_` may be text that is no number."""
    if isinstance(type_, Union):
        return any(_textual(member) for member in type_.members)
    if isinstance(type_, Array):
        return _textual(type_.items or Atom.ANY)
    return type_ is Atom.STRING or isinstance(type_, Enum)


def _edge(port: StepInput) -> Pieces[Piece] | Refusals:
    """A step input: its sources, merged and picked at run time, then its default, a parameter, where none is
    given."""
    if not isinstance(port.value, Entry):
        return _refused(SophiosErrorCode.NF_FOREIGN_EXPRESSION,
                        f'step input {port.name}: {json.dumps(port.expression)}')
    if isinstance(port.merge, Unknown) or isinstance(port.pick, Unknown):
        return _refused(SophiosErrorCode.NF_JOIN, f'step input {port.name} joins its sources in no way CWL names')
    ambiguous = _ambiguous(port)
    if ambiguous is not None:
        return _refused(SophiosErrorCode.NF_JOIN, f'step input {port.name}: {ambiguous}')
    if not port.has_default:
        return ()
    unheld = _unheld(port.default)
    if unheld is not None:
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: {unheld}')
    if _by_path(port.default):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: its default names a File or '
                        'Directory by path, which cwltool reads in a job but not in a workflow; write its location')
    declared = port.declared.type if port.declared is not None else port.type
    carried = _carried(declared)
    if carried is Carried.VALUE and _has_file(port.default):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: {_UNCARRIED}')
    return (Param(port.default, carried),)


def _by_path(value: Value) -> bool:
    """Whether a File or Directory in `value` is written by its `path` and not by its `location`."""
    match value:
        case FileValue(location=Location(uri=False)):
            return True
        case list():
            return any(_by_path(item) for item in value)
        case dict():
            return any(_by_path(item) for item in value.values())
    return False


def _ambiguous(port: StepInput) -> str | None:
    """Why a step input's join, pick or default would read `[]`, the pipeline's none, where the value may be an empty
    list, or none itself where it must be a value; None when it would not."""
    joined = len(port.sources) > 1 or port.merge is not None
    listed = any(_may_list(type_) for type_ in port.source_types)
    if port.pick is not None and not joined:
        return 'pickValue picks from a list, and one source with no linkMerge is not one'
    if port.merge is Merge.FLATTENED and any(_may_list(type_) and not lists(type_) for type_ in port.source_types):
        return 'merge_flattened takes the items of a source that is a list, and a source may be one or not'
    if port.pick is not None and listed:
        return 'a source is a list, and pickValue would take an empty one for none'
    if port.has_default and port.sources and (joined or port.pick is not None or listed):
        return 'a default applies only to one source that is not a list, where none means no value'
    if joined and port.pick is None and any(optional(type_) for type_ in port.source_types):
        return 'a source may be none, which a joined list cannot hold; pick from it with pickValue'
    return None


def _may_list(type_: Type) -> bool:
    """Whether a value of `type_` may be a list: it is one, or nothing says it is not."""
    if isinstance(type_, Union):
        return any(_may_list(member) for member in type_.members)
    return isinstance(type_, (Array, Other)) or type_ is Atom.ANY


def _tool_step(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A tool step: a default of its tool's it may take is of its input's type, and each input it binds is bound as
    `_binding` says."""
    assert isinstance(step.run, ToolNode)  # apply asks only of a tool step
    bound = {port.name: port for port in step.inputs}
    refused: list[Diagnostic] = []
    for tool_port in step.run.inputs:
        declared = tool_port.declaration
        port = bound.get(tool_port.name)
        if declared.has_default and _may_take_default(port) and not holds(declared.type, declared.default):
            refused.append(_error(SophiosErrorCode.NF_DEFAULT,
                                  f'input {tool_port.name}: its default, which the step may take, is not of its type'))
    for port in step.inputs:
        refused.extend(_binding(step, port))
    if refused:
        return Refusals(tuple(refused))
    return ()


def _binding(step: ResolvedStep, port: StepInput) -> list[Diagnostic]:
    """What a step input gives is of the shape its tool's input takes, and its default it may take of its type, a
    list of them where the step scatters it; and the tool's input has no list default, which the pipeline would take
    for an empty list it is given."""
    if port.declared is None:
        return []
    taken = port.declared.type
    if step.scatter is not None and port.name in step.scatter.inputs:
        taken = Array(taken)
    refused: list[Diagnostic] = []
    unsourced = not port.sources or any(optional(type_) for type_ in port.source_types)
    if port.has_default and unsourced and not holds(taken, port.default):
        refused.append(_error(SophiosErrorCode.NF_INPUT_VALUE,
                              f'step input {port.name}: its default is not of the type its tool takes'))
    if any(unchecked(type_, taken) for type_ in port.source_types):
        refused.append(_unchecked(port, taken))
    if not _fits_shape(port, taken):
        refused.append(_error(SophiosErrorCode.NF_JOIN, f'step input {port.name}: its sources give a list where its '
                              'tool takes one value, or one value where it takes a list'))
    if port.declared.has_default and port.declared.default is not None and _may_list(port.declared.type):
        refused.append(_error(SophiosErrorCode.NF_DEFAULT, f'input {port.name}: the step binds it, and its default is '
                              'a list, which would take the place of an empty one'))
    return refused


def _unchecked(port: StepInput, taken: Type) -> Diagnostic:
    """The refusal of a step input whose source is of a type nothing judges, such as `Any`, where the input it reaches
    states its type: the pipeline does not check the value, and cwltool does."""
    return _error(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: a source of a type that states nothing, '
                  f'such as Any, reaches an input of type {written_type(taken)}, which the pipeline does not check '
                  'its value against')


def _may_take_default(port: StepInput | None) -> bool:
    """Whether a tool input may take its tool's default: the step does not bind it, or binds it to one source alone
    that may be none."""
    if port is None:
        return True
    if port.has_default or port.merge is not None or port.pick is not None or len(port.sources) > 1:
        return False
    return not port.source_types or optional(port.source_types[0])


def _fits_shape(port: StepInput, taken: Type) -> bool:
    """Whether what a step input's sources give may be of the shape `taken`: one source as it is, else the list a join
    makes of them, or the one item a pick takes of it."""
    if len(port.sources) <= 1 and port.merge is None:
        return all(fits(type_, taken) for type_ in port.source_types)
    items: list[Type] = []
    for type_ in port.source_types:
        inner = without_null(type_)[0]
        if port.merge is Merge.FLATTENED and isinstance(inner, Array):
            items.append(inner.items or Atom.ANY)
        else:
            items.append(type_)
    if port.pick in (Pick.FIRST, Pick.ONLY):
        return all(fits(item, taken) for item in items)
    return all(fits(Array(item), taken) for item in items)


def _scatter(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A scatter: its jobs are made at run time from its inputs' values, each scattered input a list."""
    assert step.scatter is not None  # apply asks only of a scattered step
    if isinstance(step.scatter.method, Unknown):
        return _refused(SophiosErrorCode.NF_SCATTER_SHAPE, f'scatterMethod {json.dumps(step.scatter.method.value)}')
    if not step.scatter.inputs:
        return _refused(SophiosErrorCode.NF_SCATTER_SHAPE, 'a scatter over no input')
    if len(step.scatter.inputs) > 1 and step.scatter.method is None:
        return _refused(SophiosErrorCode.NF_SCATTER_SHAPE, 'a scatter over two or more inputs with no scatterMethod')
    if isinstance(step.run, ResolvedWorkflow):
        return _refused(SophiosErrorCode.NF_SCATTERED_CALL, 'a scatter on a step that calls a workflow')
    ports = {port.name: port for port in step.inputs}
    for name in step.scatter.inputs:
        port = ports.get(name)
        if port is None:
            return _refused(SophiosErrorCode.NF_SCATTER_SHAPE, f'a scatter over {name}, which the step does not bind')
        if port.sources and not isinstance(without_null(port.type)[0], Array):
            return _refused(SophiosErrorCode.NF_SCATTER_SHAPE, f'a scatter over {name}, which is not typed a list')
    return ()


def _when(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A `when` in the safe subset, typed boolean over the step's inputs, which each task decides; a skipped task's
    none of a list output would be an empty list, so a step with one is refused."""
    condition = step.condition
    assert condition is not None  # apply asks only of a conditional step
    if isinstance(step.run, ResolvedWorkflow):
        return _refused(SophiosErrorCode.NF_CONDITIONAL_CALL, 'a when on a step that calls a workflow')
    listed = [output.name for output in step.run.outputs
              if output.name in step.outputs and lists(output.declaration.type)]
    if listed:
        return _refused(SophiosErrorCode.NF_SKIPPED_OUTPUT,
                        f'step {step.name}: a skipped task gives none of {", ".join(listed)}, '
                        'which the pipeline holds as an empty list')
    if condition.expr is None or condition.type != 'boolean':
        problem = condition.problem
        if problem is None:
            problem = f'it is of type {condition.type}, not boolean'
        return _refused(SophiosErrorCode.NF_WHEN_SUBSET, f'when {json.dumps(step.quoted_when)}: {problem}')
    return ()


def _call(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A call, whose workflow's steps run as the caller's: each input it binds passes one source as it is, and its
    workflow's inputs have no default and its outputs a source."""
    assert isinstance(step.run, ResolvedWorkflow)  # apply asks only of a call
    refused: list[Diagnostic] = []
    code = SophiosErrorCode.NF_CALL_INPUT
    for port in step.inputs:
        plain = (len(port.sources) == 1 and port.expression is None and port.merge is None and port.pick is None
                 and not port.has_default and not port.computes)
        if not plain:
            refused.append(Diagnostic(Severity.ERROR, code, f'call input {port.name} is not one source as it is',
                                      fix=code.explanation.fix))
        elif not step.run.policy.partial_failure and _none_reaches(step, port):
            refused.append(_error(code, f'call input {port.name} may be none, and the workflow it calls requires it'))
    for given in step.run.inputs:
        if given.declaration.has_default and not given.declaration.shorthand:
            refused.append(Diagnostic(Severity.ERROR, code, f'workflow input {given.name} has a default',
                                      fix=code.explanation.fix))
    for output in step.run.outputs:
        if not isinstance(output.output_source, (InputRef, OutputRef)):
            missing = SophiosErrorCode.NF_OUTPUT_WITHOUT_SOURCE
            refused.append(Diagnostic(Severity.ERROR, missing, f'workflow output {output.name} names no source',
                                      fix=missing.explanation.fix))
    if step.run.policy.partial_failure and _skippable(step):
        for name in _may_scatter_nothing(step.run):
            refused.append(_error(SophiosErrorCode.NF_SCATTERED_CALL, f'step {name} scatters, under partial failure, '
                                  'in a call that may be skipped, over a list that may be empty, which the pipeline '
                                  "would take for the skipped call's none"))
    if refused:
        return Refusals(tuple(refused))
    return ()


def _none_reaches(call: ResolvedStep, port: StepInput) -> bool:
    """Whether a none may reach an input `call` requires, where cwltool refuses to make the call's job and its
    workflow's steps would run on the none; partial failure skips the call instead, in CWL and the pipeline alike."""
    return port.name in call.required_inputs and any(optional(type_) for type_ in port.source_types)


def _skippable(call: ResolvedStep) -> bool:
    """Whether partial failure may skip a call: a step's output feeds an input it requires."""
    return any(port.name in call.required_inputs and any(isinstance(ref, OutputRef) for ref in port.sources)
               for port in call.inputs)


def _may_scatter_nothing(workflow: ResolvedWorkflow) -> list[str]:
    """The scattered tool steps of `workflow`, at any depth, whose scattered inputs are not all lists of one item or
    more that their workflow is given."""
    given = {each.name: each.value for each in workflow.inputs if each.has_value}
    found: list[str] = []
    for step in workflow.steps:
        if isinstance(step.run, ResolvedWorkflow):
            found.extend(_may_scatter_nothing(step.run))
            continue
        if step.scatter is None:
            continue
        for port in step.inputs:
            refs = [ref for ref in port.sources if isinstance(ref, InputRef)]
            value = given.get(refs[0].name) if len(port.sources) == 1 and refs else None
            if port.name in step.scatter.inputs and not (isinstance(value, list) and value):
                found.append(step.name)
                break
    return found


def _tolerate(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A tool step under partial failure, whose task may exit tolerated before it writes its files: an output that
    takes the first file or its text is refused, as cwltool fails the run where there is none."""
    assert isinstance(step.run, ToolNode)  # apply asks only of a tool step
    body = step.run.own
    outputs = body.outputs if body is not None else ()
    refused: list[Diagnostic] = []
    for port in outputs:
        if port.capture is None or port.capture.output_eval is None:
            continue
        refused.append(_error(SophiosErrorCode.NF_TOLERATED_OUTPUT, f'output {port.name} takes the '
                              f'{port.capture.output_eval} of the files its glob matches, of which a tolerated exit '
                              'may have written none'))
    if refused:
        return Refusals(tuple(refused))
    return ()


def _container(need: Need) -> Pieces[Piece] | Refusals:
    """The image a tool runs in, named one way: cwltool runs a `dockerImageId` beside a `dockerPull` in its place."""
    named: list[str] = []
    if isinstance(need.body, Container):
        named = [image for image in (need.body.pull, need.body.image_id) if image]
    if not named:
        return _refused(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} names no image')
    if len(named) > 1:
        return _refused(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{need.name} names its image by dockerPull and by dockerImageId')
    return (Image(named[0]),)


def _count(value: Value | Computed, name: str, refused: list[Diagnostic]) -> int | None:
    """A positive number written for `name`, rounded up to a whole one; None for none."""
    match value:
        case None:
            return None
        case Computed(text=text):
            code = SophiosErrorCode.NF_FOREIGN_EXPRESSION
            refused.append(Diagnostic(Severity.ERROR, code, f'{name} {text}', fix=code.explanation.fix))
            return None
        case bool():
            pass
        case int() | float() if math.isfinite(value) and value > 0:
            return math.ceil(value)
    code = SophiosErrorCode.NF_TOOL_SHAPE
    refused.append(Diagnostic(Severity.ERROR, code, f'{name} {json.dumps(value)} is not a positive number',
                              fix=code.explanation.fix))
    return None


def _amount(minimum: Value | Computed, maximum: Value | Computed, name: str, refused: list[Diagnostic]) -> int | None:
    """The minimum asked for, else the maximum, as cwltool reads them, each a positive number; a minimum above the
    maximum is refused, as cwltool refuses it."""
    low = _count(minimum, f'{name} minimum', refused)
    high = _count(maximum, f'{name} maximum', refused)
    if low is None or high is None:
        return low if low is not None else high
    assert isinstance(minimum, (int, float)) and isinstance(maximum, (int, float))  # each is a count
    if minimum > maximum:
        code = SophiosErrorCode.NF_TOOL_SHAPE
        refused.append(Diagnostic(Severity.ERROR, code, f'{name} minimum {minimum} is above its maximum {maximum}',
                                  fix=code.explanation.fix))
    return low


def _resources(need: Need) -> Pieces[Piece] | Refusals:
    """Cores and memory: each the minimum asked for, else the maximum."""
    asked = need.body if isinstance(need.body, Asked) else Asked()
    refused: list[Diagnostic] = []
    cpus = _amount(asked.cores_min, asked.cores_max, f'{need.name} cores', refused)
    memory = _amount(asked.ram_min, asked.ram_max, f'{need.name} ram', refused)
    if refused:
        return Refusals(tuple(refused))
    return (Resources(cpus, memory),)


def _accelerator(need: Need) -> Pieces[Piece] | Refusals:
    """GPUs, the minimum asked for, else the maximum, else one; a note for each field no directive checks."""
    asked = need.body if isinstance(need.body, Accelerator) else Accelerator()
    refused: list[Diagnostic] = []
    count = _amount(asked.devices_min, asked.devices_max, f'{need.name} devices', refused)
    if refused:
        return Refusals(tuple(refused))
    notes = tuple(Note(Diagnostic(
        Severity.NOTE, SophiosErrorCode.UNCHECKED_CUDA_FIELD,
        f'{need.name} {name} {json.dumps(value)} is not checked: the accelerator directive asks only for a number of '
        'GPUs'))
        for name, value in asked.unchecked)
    return (Gpus(count if count is not None else 1), *notes)


def _network(need: Need) -> Pieces[Piece] | Refusals:
    """Network access the tool is allowed, which every task has; a tool denied it is refused, as no directive
    takes the network from a task."""
    allowed = need.body.allowed if isinstance(need.body, Network) else None
    if allowed is True:
        return ()
    if isinstance(allowed, str):
        return _refused(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{need.name} networkAccess {allowed}')
    return _refused(SophiosErrorCode.NF_TOOL_SHAPE,
                    f'{need.name} denies the tool the network, which a task has whatever the tool says')


#: The Nextflow target's answer for every construct.
NEXTFLOW: Final[BackDoor[Piece]] = BackDoor(
    dialect='nextflow',
    workflow_input=_workflow_input,
    workflow_output=_workflow_output,
    call=_call,
    tool_step=_tool_step,
    edge=_edge,
    scatter=_scatter,
    when=_when,
    tolerate=_tolerate,
    command=command,
    container=_container,
    environment=_nothing,
    staging=_nothing,
    resources=_resources,
    accelerator=_accelerator,
    network=_network,
    shell=_nothing,
    inert=_nothing,
    expression=Refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION,
                      SophiosErrorCode.NF_FOREIGN_EXPRESSION.explanation.fix),
    tool_feature=Refuse(SophiosErrorCode.NF_FOREIGN_FEATURE, SophiosErrorCode.NF_FOREIGN_FEATURE.explanation.fix),
    process=Refuse(SophiosErrorCode.NF_FOREIGN_PROCESS, SophiosErrorCode.NF_FOREIGN_PROCESS.explanation.fix),
)
