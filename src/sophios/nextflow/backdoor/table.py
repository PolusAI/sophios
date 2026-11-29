"""The Nextflow back door's table: what a Nextflow pipeline makes of each construct of the resolved view.

A construct this table lowers yields the pieces `assemble` writes; one it refuses carries its code and fix. The
environment and the staging a tool asks for are its command's, which its process runs before the command.
"""
import math
from typing import Final

from ...ir.backdoor import BackDoor, Pieces, Refuse, Refusals
from ...ir.resolved import Entry, InputRef, OutputRef, StepInput, WorkflowInput, WorkflowOutput
from ...lang.diagnostics import Diagnostic, Severity
from ...lang.error_codes import SophiosErrorCode
from ...lang.nodes import Value
from ...lang.tools import Accelerator, Computed, Container, Need, Resources as Asked
from ...lang.types import Array, Atom, optional, without_null
from ...lang.values import FileValue
from .pieces import Carried, Feed, Gpus, Image, Note, Param, Piece, Publish, Resources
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


def _workflow_input(given: WorkflowInput) -> Pieces[Piece] | Refusals:
    """The parameter of a workflow input: its value, else its default; a required one with neither is refused."""
    inner = without_null(given.declaration.type)[0]
    carried = Carried.VALUE
    if inner in (Atom.FILE, Atom.DIRECTORY):
        carried = Carried.PATH
    elif isinstance(inner, Array) and without_null(inner.items or Atom.ANY)[0] in (Atom.FILE, Atom.DIRECTORY):
        carried = Carried.PATHS
    value = given.value if given.has_value else None
    if value is None and given.declaration.has_default:
        value = given.declaration.default
    if value is None and not optional(given.declaration.type):
        return _refused(SophiosErrorCode.NF_INPUT_WITHOUT_VALUE, f'workflow input {given.name} has no value')
    if _unplaced(value):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'workflow input {given.name}: a File or Directory is nowhere')
    return (Param(value, carried),)


def _workflow_output(output: WorkflowOutput) -> Pieces[Piece] | Refusals:
    source = output.output_source
    inner, is_optional = without_null(output.declaration.type)
    if isinstance(source, (InputRef, OutputRef)):
        listed = isinstance(inner, Array) and not is_optional
        items = without_null(inner.items or Atom.ANY)[0] if isinstance(inner, Array) else inner
        return (Publish(source, listed, isinstance(source, InputRef) and items is Atom.FLOAT),)
    return _refused(SophiosErrorCode.NF_TOOL_SHAPE, f'workflow output {output.name} names no source')


def _edge(port: StepInput) -> Pieces[Piece] | Refusals:
    if not isinstance(port.value, Entry):
        return _refused(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'step input {port.name}: {port.expression!r}')
    if len(port.sources) > 1 or port.merge is not None or port.pick is not None:
        return _refused(SophiosErrorCode.NF_JOIN, f'step input {port.name} joins its sources')
    if port.sources:
        return (Feed(port.sources[0]),)
    if _unplaced(port.default):
        return _refused(SophiosErrorCode.NF_INPUT_VALUE, f'step input {port.name}: a File or Directory is nowhere')
    return (Feed(None, port.default),)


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


#: What the table answers a construct it does not lower yet.
_NOT_YET: Final = Refuse(SophiosErrorCode.NF_FIELD, 'Compile with `--target cwl`.')

#: The Nextflow target's answer for every construct.
NEXTFLOW: Final[BackDoor[Piece]] = BackDoor(
    workflow_input=_workflow_input,
    workflow_output=_workflow_output,
    call=_NOT_YET,
    tool_step=_nothing,
    edge=_edge,
    scatter=_NOT_YET,
    when=_NOT_YET,
    tolerate=Refuse(SophiosErrorCode.NF_PARTIAL_FAILURE, 'Compile without partial failure, or with `--target cwl`.'),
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
