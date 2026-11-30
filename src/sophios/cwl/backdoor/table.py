"""The CWL back door's table: what a CWL document makes of each construct of the resolved view.

CWL runs what it was given, so a tool's command, container and needs are written by its process as it was read or
spelled, and the table writes nothing for them. What another language sealed is refused, each with its code and fix.
"""
from copy import deepcopy
from typing import Final

from ...ir.backdoor import BackDoor, Pieces, Refuse, Refusals
from ...ir.resolved import (
    Entry, InputRef, OutputRef, OutputSource, Raw, ResolvedStep, ResolvedWorkflow, StepInput, StepValue, Verbatim,
    WorkflowInput, WorkflowOutput, spelling,
)
from ...lang.diagnostics import Diagnostic, Locator, Severity
from ...lang.error_codes import SophiosErrorCode
from ...lang.nodes import Value
from ...lang.sealed import Sealed
from ...lang.subset import boolean_problem, written_text
from ...lang.tools import ToolNode
from ...lang.types import Atom, PortDeclaration, declares_type, without_null
from ...lang.values import write_value
from .lowering import process_of
from .pieces import BindingPiece, BoundaryPiece, CallPiece, Note, Piece, PortPiece, ProcessPiece, ScatterPiece, \
    TolerantPiece, WhenPiece
from .spelling import crosses_width, port_type, scalar_width

#: The language whose sealed source this door writes back.
_DIALECT: Final = 'cwl'


def own_source(sealed: Sealed | None) -> tuple[tuple[str, Value], ...]:
    """The keys `sealed` holds, verbatim and in written order, when they are CWL; none of another language's, whose
    items the table answers."""
    if sealed is None or sealed.dialect != _DIALECT:
        return ()
    return sealed.source


def _nothing(node: object) -> Pieces[Piece]:
    """A construct the document needs nothing written for: its process says it."""
    return ()


def _workflow_input(given: WorkflowInput) -> Pieces[Piece]:
    return (PortPiece(_port(given.declaration)),)


def _workflow_output(output: WorkflowOutput) -> Pieces[Piece] | Refusals:
    """A workflow output; `cwl-s004` where its source reaches it only as a number of another width, which no
    `outputSource` converts."""
    source = output.source_declaration
    if source is not None and declares_type(output.declaration) and crosses_width(source, output.declaration):
        code = SophiosErrorCode.CWL_NUMBER_WIDTH
        refusal = Diagnostic(Severity.ERROR, code, f'workflow output {output.name}: {port_type(source)!r} into '
                             f'{port_type(output.declaration)!r}, numbers of two widths', fix=code.explanation.fix)
        return Refusals((refusal,))
    return (PortPiece(_port(output.declaration, output.output_source)),)


def _call(step: ResolvedStep) -> Pieces[Piece]:
    """The boundary of the workflow `step` calls, which its own document writes."""
    called = step.run
    assert isinstance(called, ResolvedWorkflow)  # the walk asks `call` of a step that calls a workflow
    inputs = tuple((each.name, _port(each.declaration)) for each in called.inputs)
    outputs = tuple((each.name, _port(each.declaration, each.output_source)) for each in called.outputs)
    return (CallPiece(inputs, outputs),)


def _tool_step(step: ResolvedStep) -> Pieces[Piece] | Refusals:
    """The process the step runs; `cwl-s003` for a tool another language sealed, whose source CWL does not run."""
    tool = step.run
    assert isinstance(tool, ToolNode)  # the walk asks `tool_step` of a step that runs a tool
    if tool.sealed is not None and tool.sealed.dialect != _DIALECT:
        code = SophiosErrorCode.CWL_FOREIGN_PROCESS
        refusal = Diagnostic(Severity.ERROR, code, f'{tool.run_path}: a process of {tool.sealed.dialect}',
                             fix=code.explanation.fix)
        return Refusals((refusal,))
    return (ProcessPiece(process_of(tool)),)


def _edge(given: StepInput) -> Pieces[Piece] | Refusals:
    """One `in:` entry; one whose source reaches its input only as a number of another width read at the input's
    width, and `cwl-s004` where it is no one source into one unscattered number. A `valueFrom` makes the value, whose
    type cwltool does not check."""
    declared = given.declared
    if declared is None or given.computes:
        return (BindingPiece(_binding(given.value)),)
    sources = [declaration for declaration in given.source_declarations if declaration is not None]
    if not any(crosses_width(declaration, declared) for declaration in sources):
        return (BindingPiece(_binding(given.value)),)
    source = _one_number(given)
    given_width = scalar_width(sources[0])
    taken_width = scalar_width(declared)
    if source is None or given_width is None or taken_width is None:
        code = SophiosErrorCode.CWL_NUMBER_WIDTH
        refusal = Diagnostic(Severity.ERROR, code, f'step input {given.name}: {port_type(sources[0])!r} into '
                             f'{port_type(declared)!r}, numbers of two widths', fix=code.explanation.fix)
        return Refusals((refusal,))
    return (BoundaryPiece(spelling(source), taken_width.value),)


def _one_number(given: StepInput) -> InputRef | OutputRef | None:
    """The one source of a step input that is that source alone, both of them scalar numbers of one kind: no merge,
    pick, default, field beside them or scatter; None for any other input."""
    entry = given.value
    if not isinstance(entry, Entry) or len(entry.sources) != 1 or given.declared is None:
        return None
    if entry.merge is not None or entry.pick is not None or entry.has_default:
        return None
    if own_source(entry.sealed):
        return None
    number = without_null(given.declared.type)[0]
    if number not in (Atom.INT, Atom.FLOAT) or without_null(given.source_types[0])[0] is not number:
        return None
    return entry.sources[0]


def _scatter(step: ResolvedStep) -> Pieces[Piece]:
    scatter = step.scatter
    assert scatter is not None  # the walk asks `scatter` of a scattered step
    method: Value = None
    if scatter.method is not None:
        method = scatter.method.value
    return (ScatterPiece(tuple(scatter.inputs), method),)


def _when(step: ResolvedStep) -> Pieces[Piece]:
    """The `when` as the author wrote it: the tree as the subset writes it, or the text the subset does not read;
    `wic056` when it cannot give `true` or `false`, which cwltool stops the run at."""
    condition = step.condition
    assert condition is not None  # the walk asks `when` of a step that has one
    authored: Value
    if condition.expr is not None:
        authored = written_text(condition.expr)
    else:
        authored = condition.written
    problem = boolean_problem(step.quoted_when, condition.type)
    if problem is None:
        return (WhenPiece(authored),)
    note = Diagnostic(Severity.NOTE, SophiosErrorCode.WHEN_NOT_BOOLEAN,
                      f'when {problem}: cwltool stops the run when it gives anything but true or false',
                      step.span, Locator(step=step.name))
    return (WhenPiece(authored), Note(note))


def _tolerate(step: ResolvedStep) -> Pieces[Piece]:
    return (TolerantPiece(),)


def _binding(value: StepValue) -> str | dict[str, Value]:
    """One `in:` entry: the source alone as the bare string, which means what `{source: ...}` does, or a mapping."""
    match value:
        case Raw(text=text):
            return text
        case Entry(sources=sources, merge=merge, pick=pick, default=default, has_default=has_default, sealed=sealed):
            known: dict[str, Value] = {}
            if sources:
                texts: list[Value] = [spelling(source) for source in sources]
                # One source stays a list beside `linkMerge`, which merges a list.
                known['source'] = texts if len(texts) > 1 or merge is not None else texts[0]
            if merge is not None:
                known['linkMerge'] = merge.value
            if pick is not None:
                known['pickValue'] = pick.value
            if has_default:
                known['default'] = write_value(default)
            known.update({key: deepcopy(field) for key, field in own_source(sealed)})
            return known['source'] if list(known) == ['source'] and isinstance(known['source'], str) else known


def _port(declaration: PortDeclaration, source: OutputSource = None) -> Value:
    """A workflow input or output, without assigning meaning to opaque fields."""
    if declaration.shorthand:
        return port_type(declaration)
    known: dict[str, Value] = {'type': port_type(declaration)}
    if declaration.has_format:
        known['format'] = deepcopy(declaration.format)
    if declaration.has_default:
        known['default'] = write_value(declaration.default)
    match source:
        case None:
            pass
        case InputRef() | OutputRef():
            known['outputSource'] = spelling(source)
        case Verbatim(value=value):
            known['outputSource'] = deepcopy(value)
    known.update({name: deepcopy(value) for name, value in own_source(declaration.sealed)})
    return known


#: The CWL target's answer for every construct.
CWL: Final[BackDoor[Piece]] = BackDoor(
    dialect=_DIALECT,
    workflow_input=_workflow_input,
    workflow_output=_workflow_output,
    call=_call,
    tool_step=_tool_step,
    edge=_edge,
    scatter=_scatter,
    when=_when,
    tolerate=_tolerate,
    command=_nothing,
    container=_nothing,
    environment=_nothing,
    staging=_nothing,
    resources=_nothing,
    accelerator=_nothing,
    network=_nothing,
    shell=_nothing,
    inert=_nothing,
    expression=Refuse(SophiosErrorCode.CWL_FOREIGN_EXPRESSION,
                      SophiosErrorCode.CWL_FOREIGN_EXPRESSION.explanation.fix),
    tool_feature=Refuse(SophiosErrorCode.CWL_FOREIGN_FEATURE, SophiosErrorCode.CWL_FOREIGN_FEATURE.explanation.fix),
    process=Refuse(SophiosErrorCode.CWL_FOREIGN_PROCESS, SophiosErrorCode.CWL_FOREIGN_PROCESS.explanation.fix),
)
