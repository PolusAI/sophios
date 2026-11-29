"""The Nextflow back door's table: what a Nextflow pipeline makes of each construct of the resolved view.

A construct this table lowers yields the pieces `assemble` writes; one it refuses carries its code and fix. The
environment and the staging a tool asks for are its command's, which its process runs before the command.
"""
import math
from typing import Final

from ...ir.backdoor import BackDoor, Pieces, Refuse, Refusals
from ...ir.resolved import (
    Entry, InputRef, OutputRef, ResolvedStep, ResolvedWorkflow, StepInput, WorkflowInput, WorkflowOutput,
)
from ...lang.diagnostics import Diagnostic, Severity
from ...lang.error_codes import SophiosErrorCode
from ...lang.nodes import Value
from ...lang.tools import Accelerator, Computed, Container, Need, Resources as Asked, ToolNode
from ...lang.types import Array, Atom, Type, Unknown, lists, optional, without_null
from ...lang.values import FileValue
from .pieces import Carried, Gpus, Image, Note, Param, Piece, Publish, Resources
from .process import command


def _refused(code: SophiosErrorCode, message: str) -> Refusals:
    return Refusals((Diagnostic(Severity.ERROR, code, message, fix=code.explanation.fix),))


def _nothing(node: object) -> Pieces[Piece]:
    """A construct the pipeline needs nothing written for."""
    return ()


def _unplaced(value: Value) -> bool:
    """Whether `value` holds a File or Directory that is nowhere, such as a file literal of its `contents`."""
    match value:
        case FileValue():
            return value.location is None
        case list():
            return any(_unplaced(item) for item in value)
        case dict():
            return any(_unplaced(item) for item in value.values())
    return False


def _carried(type_: Type) -> Carried:
    """How a value of `type_` reaches a process: a File or Directory as one path, a list of them as paths."""
    inner = without_null(type_)[0]
    if inner in (Atom.FILE, Atom.DIRECTORY):
        return Carried.PATH
    if isinstance(inner, Array) and without_null(inner.items or Atom.ANY)[0] in (Atom.FILE, Atom.DIRECTORY):
        return Carried.PATHS
    return Carried.VALUE


def _workflow_input(given: WorkflowInput) -> Pieces[Piece] | Refusals:
    """The parameter of a workflow input: its value, else its default; a required one with neither is refused."""
    value = given.value if given.has_value else None
    if value is None and given.declaration.has_default:
        value = given.declaration.default
    if value is None and not optional(given.declaration.type):
        return _refused(SophiosErrorCode.NF_INPUT_WITHOUT_VALUE, f'workflow input {given.name} has no value')
    if value is None and lists(given.declaration.type):
        return _refused(SophiosErrorCode.NF_ABSENT_OPTIONAL,
                        f'workflow input {given.name} is a list with no value, which the pipeline holds as an empty one')
    if _unplaced(value):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'workflow input {given.name}: a File or Directory is nowhere')
    return (Param(value, _carried(given.declaration.type)),)


def _depth(type_: Type) -> int:
    """The list levels of `type_`, outermost first, through each `null` it allows."""
    inner = without_null(type_)[0]
    if isinstance(inner, Array):
        return 1 + _depth(inner.items or Atom.ANY)
    return 0


def _workflow_output(output: WorkflowOutput) -> Pieces[Piece] | Refusals:
    """What a workflow output publishes: its source's value, its floats and doubles numbers again where a parameter,
    which holds each as its text, gives them."""
    source = output.output_source
    if not isinstance(source, (InputRef, OutputRef)):
        return _refused(SophiosErrorCode.NF_OUTPUT_WITHOUT_SOURCE, f'workflow output {output.name} names no source')
    inner = without_null(output.declaration.type)[0]
    items = without_null(inner.items or Atom.ANY)[0] if isinstance(inner, Array) else inner
    floats = items in (Atom.FLOAT, Atom.DOUBLE)
    return (Publish(_depth(output.declaration.type), floats),)


def _edge(port: StepInput) -> Pieces[Piece] | Refusals:
    """A step input: its sources, merged and picked at run time, then its default, a parameter, where none is
    given."""
    if not isinstance(port.value, Entry):
        return _refused(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'step input {port.name}: {port.expression!r}')
    if isinstance(port.merge, Unknown) or isinstance(port.pick, Unknown):
        return _refused(SophiosErrorCode.NF_JOIN, f'step input {port.name} joins its sources in no way CWL names')
    ambiguous = _ambiguous(port)
    if ambiguous is not None:
        return _refused(SophiosErrorCode.NF_JOIN, f'step input {port.name}: {ambiguous}')
    if not port.has_default:
        return ()
    if _unplaced(port.default):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: a File or Directory is nowhere')
    declared = port.declared.type if port.declared is not None else port.type
    return (Param(port.default, _carried(declared)),)


def _ambiguous(port: StepInput) -> str | None:
    """Why a step input's join, pick or default would read `[]`, the pipeline's none, where the value may be an empty
    list, or none itself where it must be a value; None when it would not."""
    joined = len(port.sources) > 1 or port.merge is not None
    listed = any(lists(type_) for type_ in port.source_types)
    if port.pick is not None and not joined:
        return 'pickValue picks from a list, and one source with no linkMerge is not one'
    if port.pick is not None and listed:
        return 'a source is a list, and pickValue would take an empty one for none'
    if port.has_default and port.sources and (joined or port.pick is not None or listed):
        return 'a default applies only to one source that is not a list, where none means no value'
    if joined and port.pick is None and any(optional(type_) for type_ in port.source_types):
        return 'a source may be none, which a joined list cannot hold; pick from it with pickValue'
    return None


def _scatter(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A scatter: its jobs are made at run time from its inputs' values, each scattered input a list."""
    assert step.scatter is not None  # apply asks only of a scattered step
    if isinstance(step.scatter.method, Unknown):
        return _refused(SophiosErrorCode.NF_SCATTER_SOURCE, f'scatterMethod {step.scatter.method.value!r}')
    if isinstance(step.run, ResolvedWorkflow):
        return _refused(SophiosErrorCode.NF_SCATTERED_CALL, 'a scatter on a step that calls a workflow')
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
        return _refused(SophiosErrorCode.NF_WHEN_SUBSET, f'when {step.quoted_when!r}: {condition.problem}')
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
            refused.append(Diagnostic(Severity.ERROR, code, f'call input {port.name} may be none, and the workflow '
                                      'it calls requires it', fix=code.explanation.fix))
    for given in step.run.inputs:
        if given.declaration.has_default and not given.declaration.shorthand:
            refused.append(Diagnostic(Severity.ERROR, code, f'workflow input {given.name} has a default',
                                      fix=code.explanation.fix))
    for output in step.run.outputs:
        if not isinstance(output.output_source, (InputRef, OutputRef)):
            missing = SophiosErrorCode.NF_OUTPUT_WITHOUT_SOURCE
            refused.append(Diagnostic(Severity.ERROR, missing, f'workflow output {output.name} names no source',
                                      fix=missing.explanation.fix))
    if refused:
        return Refusals(tuple(refused))
    return ()


def _none_reaches(call: ResolvedStep, port: StepInput) -> bool:
    """Whether a none may reach an input `call` requires, where cwltool refuses to make the call's job and its
    workflow's steps would run on the none; partial failure skips the call instead, in CWL and the pipeline alike."""
    return port.name in call.required_inputs and any(optional(type_) for type_ in port.source_types)


def _tolerate(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """A tool step under partial failure, whose task may exit tolerated before it writes its files: an output that
    takes the first file or its text is refused, as cwltool fails the run where there is none."""
    assert isinstance(step.run, ToolNode)  # apply asks only of a tool step
    body = step.run.own
    outputs = body.outputs if body is not None else ()
    refused: list[Diagnostic] = []
    code = SophiosErrorCode.NF_TOLERATED_OUTPUT
    for port in outputs:
        if port.capture is None or port.capture.output_eval is None:
            continue
        refused.append(Diagnostic(Severity.ERROR, code, f'output {port.name} takes the {port.capture.output_eval} of '
                                  'the files its glob matches, of which a tolerated exit may have written none',
                                  fix=code.explanation.fix))
    if refused:
        return Refusals(tuple(refused))
    return ()


def _container(need: Need) -> Pieces[Piece] | Refusals:
    image = None
    if isinstance(need.body, Container):
        image = need.body.pull or need.body.image_id
    if not image:
        return _refused(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} names no image')
    return (Image(image),)


def _count(value: Value | Computed, name: str, refused: list[Diagnostic]) -> int | None:
    """A positive number written for `name`, rounded up to a whole one; None for none."""
    match value:
        case None:
            return None
        case Computed(text=text):
            code = SophiosErrorCode.NF_FOREIGN_EXPRESSION
            refused.append(Diagnostic(Severity.ERROR, code, f'{name} {text!r}', fix=code.explanation.fix))
            return None
        case bool():
            pass
        case int() | float() if math.isfinite(value) and value > 0:
            return math.ceil(value)
    code = SophiosErrorCode.NF_TOOL_SHAPE
    refused.append(Diagnostic(Severity.ERROR, code, f'{name} {value!r} is not a positive number',
                              fix=code.explanation.fix))
    return None


def _resources(need: Need) -> Pieces[Piece] | Refusals:
    """Cores and memory: each the minimum asked for, else the maximum, as cwltool reads them."""
    asked = need.body if isinstance(need.body, Asked) else Asked()
    refused: list[Diagnostic] = []
    cores = asked.cores_max if asked.cores_min is None else asked.cores_min
    ram = asked.ram_max if asked.ram_min is None else asked.ram_min
    cpus = _count(cores, f'{need.name} cores', refused)
    memory = _count(ram, f'{need.name} ram', refused)
    if refused:
        return Refusals(tuple(refused))
    return (Resources(cpus, memory),)


def _accelerator(need: Need) -> Pieces[Piece] | Refusals:
    """GPUs, the minimum asked for, else the maximum, else one; a note for each field no directive checks."""
    asked = need.body if isinstance(need.body, Accelerator) else Accelerator()
    refused: list[Diagnostic] = []
    devices = asked.devices_max if asked.devices_min is None else asked.devices_min
    count = _count(devices, f'{need.name} devices', refused) if devices is not None else 1
    if refused or count is None:
        return Refusals(tuple(refused))
    notes = tuple(Note(Diagnostic(
        Severity.NOTE, SophiosErrorCode.UNCHECKED_CUDA_FIELD,
        f'{need.name} {name} {value!r} is not checked: the accelerator directive asks only for a number of GPUs'))
        for name, value in asked.unchecked)
    return (Gpus(count), *notes)


#: The Nextflow target's answer for every construct.
NEXTFLOW: Final[BackDoor[Piece]] = BackDoor(
    workflow_input=_workflow_input,
    workflow_output=_workflow_output,
    call=_call,
    tool_step=_nothing,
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
    network=_nothing,
    shell=_nothing,
    inert=_nothing,
    expression=Refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION,
                      SophiosErrorCode.NF_FOREIGN_EXPRESSION.explanation.fix),
    tool_feature=Refuse(SophiosErrorCode.NF_FOREIGN_FEATURE, SophiosErrorCode.NF_FOREIGN_FEATURE.explanation.fix),
    process=Refuse(SophiosErrorCode.NF_FOREIGN_PROCESS, SophiosErrorCode.NF_FOREIGN_PROCESS.explanation.fix),
)
