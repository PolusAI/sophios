"""The CWL of an applied view: one document per workflow and a job input document beside each, put together from the
pieces the table lowered.

What only the document has -- the requirements its steps imply, the EDAM namespace, a `when` written for the run
policy, a step's `run:` file name and the order of keys -- is computed here, once, and nothing else reads it. Opaque
CWL is copied, never inspected.
"""
from collections.abc import Mapping
from copy import deepcopy
from typing import TypeVar

from ...ir.backdoor import AppliedView, Key, apply
from ...ir.names import NAMESPACE_SEPARATOR
from ...ir.namespaces import EDAM_NAMESPACE
from ...ir.policy import RunPolicy
from ...ir.refusals import NotLowered
from ...ir.resolved import ResolvedStep, ResolvedWorkflow
from ...lang.diagnostics import Diagnostic
from ...lang.nodes import Value
from ...lang.spans import SourceSpan
from ...lang.tools import ToolNode
from ...lang.types import PortDeclaration
from ...lang.values import write_value
from .. import CWL_VERSION
from .artifacts import CompilationArtifact, Cwl, Inlining
from .pieces import BindingPiece, CallPiece, Note, Piece, PortPiece, ProcessPiece, ScatterPiece, TolerantPiece, \
    WhenPiece
from .policy import effective_when, tolerant_tool
from .table import CWL, own_source

T = TypeVar('T')
_Pieces = Mapping[Key, tuple[Piece, ...]]
_Ports = tuple[tuple[str, Value], ...]


def artifact_tree(view: ResolvedWorkflow) -> CompilationArtifact:
    """The CWL of `view`, applied by the table.

    Raises:
        NotLowered: The table refuses the view: every refusal, each with its code and fix.
    """
    applied = apply(view, CWL)
    if isinstance(applied, NotLowered):
        raise applied
    return assemble(applied)


def notes(applied: AppliedView[Piece]) -> tuple[Diagnostic, ...]:
    """The notes the table made of `applied`, in the order of its steps."""
    return tuple(piece.diagnostic for pieces in applied.pieces.values() for piece in pieces if isinstance(piece, Note))


def assemble(applied: AppliedView[Piece]) -> CompilationArtifact:
    """The CWL of `applied`: one artifact per document, each tool step's process beside it, named by the root and
    the step that runs it (`<root>~<address>`)."""
    view = applied.view
    pieces = applied.pieces
    inputs = tuple((each.name, _lowered(pieces, Key('workflow_input', None, each.name), PortPiece).written)
                   for each in view.inputs)
    outputs = tuple((each.name, _lowered(pieces, Key('workflow_output', None, each.name), PortPiece).written)
                    for each in view.outputs)
    return _artifact(pieces, view, inputs, outputs, view.name, view.name, (), None)


def _piece(pieces: _Pieces, key: Key, kind: type[T]) -> T | None:
    return next((piece for piece in pieces.get(key, ()) if isinstance(piece, kind)), None)


def _lowered(pieces: _Pieces, key: Key, kind: type[T]) -> T:
    """The piece of `kind` the table lowered `key` into; one it did not is a defect of the table."""
    piece = _piece(pieces, key, kind)
    if piece is None:
        raise ValueError(f'the CWL table lowered no {kind.__name__} for {key}')
    return piece


def _artifact(pieces: _Pieces, workflow: ResolvedWorkflow, inputs: _Ports, outputs: _Ports, root: str, name: str,
              namespace: tuple[str, ...], span: SourceSpan | None) -> CompilationArtifact:
    """`workflow` as the document `name`, in the document tree of `root`, and what runs in its steps."""
    # Each step's `when`, written for the run policy.
    whens = [effective_when(_authored(pieces, step), step.required_inputs, workflow.policy) for step in workflow.steps]
    return CompilationArtifact(
        namespace, name, f'{name}.cwl', _document(pieces, workflow, inputs, outputs, whens, root),
        write_value(workflow.values),
        tuple(_child(pieces, step, root, namespace, workflow.policy) for step in workflow.steps),
        Inlining(workflow.inlineable, span))


def _authored(pieces: _Pieces, step: ResolvedStep) -> Value:
    """A step's `when` as its author wrote it; None without one."""
    piece = _piece(pieces, Key('when', step.name), WhenPiece)
    if piece is None:
        return None
    return piece.authored


def _child(pieces: _Pieces, step: ResolvedStep, root: str, namespace: tuple[str, ...],
           policy: RunPolicy) -> CompilationArtifact:
    """What `step` runs, as an artifact: a called workflow's document tree, or a tool's file."""
    match step.run:
        case ResolvedWorkflow() as called:
            call = _lowered(pieces, Key('call', step.name), CallPiece)
            return _artifact(pieces, called, call.inputs, call.outputs, root, _file(root, step),
                             (*namespace, step.local), step.span)
        case ToolNode() as tool:
            process = _lowered(pieces, Key('tool_step', step.name), ProcessPiece).process
            if _piece(pieces, Key('tolerate', step.name), TolerantPiece) is not None:
                process = tolerant_tool(process, policy)
            return CompilationArtifact((step.local,), _file(root, step), tool.run_path, process, {})


def _file(root: str, step: ResolvedStep) -> str:
    """The stem of the file `step`'s process is written to, beside the root: `<root>~<address>`. No root name
    contains `~`, so the first one splits it off, and an address is unique in its root."""
    return f'{root}{NAMESPACE_SEPARATOR}{step.name}'


def _document(pieces: _Pieces, workflow: ResolvedWorkflow, inputs: _Ports, outputs: _Ports, whens: list[Value],
              root: str) -> Cwl:
    """The CWL `workflow` is written as: known keys in one fixed order, then the author's other keys in the order
    they were written."""
    document: dict[str, Value] = {
        'steps': [_step(pieces, step, when, root) for step, when in zip(workflow.steps, whens, strict=True)],
        'cwlVersion': CWL_VERSION,
        'class': 'Workflow',
    }
    namespaces = dict(workflow.namespaces)
    if _uses_edam(workflow):
        namespaces[EDAM_NAMESPACE[0]] = EDAM_NAMESPACE[1]
    if namespaces:
        document['$namespaces'] = deepcopy(namespaces)
    others = own_source(workflow.sealed)
    document.update((key, None) for key, _ in others if key == '$schemas')  # its place, filled below
    document['inputs'] = dict(inputs)
    document['outputs'] = dict(outputs)
    if requirements := _requirements(workflow, whens):
        document['requirements'] = requirements
    # The `requirements:` mapping the author wrote is in the one written above.
    document.update({key: deepcopy(value) for key, value in others
                     if key != 'requirements' or not isinstance(value, dict)})
    return document


def _step(pieces: _Pieces, step: ResolvedStep, when: Value, root: str) -> dict[str, Value]:
    """One step in canonical order. A call's ports are its workflow's boundary, in that workflow's order, so `out:`
    is the step's outputs whatever it runs."""
    known: dict[str, Value] = {
        'id': step.local,
        'in': {entry.name: _lowered(pieces, Key('edge', step.name, entry.name), BindingPiece).written
               for entry in step.inputs},
        # The file the step's process is written to, beside every other document of the tree.
        'run': f'{_file(root, step)}.cwl',
        'out': list(step.outputs),
    }
    others = dict(own_source(step.sealed))
    scatter = _piece(pieces, Key('scatter', step.name), ScatterPiece)
    # A `scatterMethod` the scatter does not hold is the first of the step's other keys, and is written before `when`,
    # which the other keys hold too where the subset does not read it.
    method: Value
    if scatter is not None and scatter.method is not None:
        method = scatter.method
    else:
        method = others.pop('scatterMethod', None)
    others.pop('when', None)
    if scatter is not None:
        known['scatter'] = list(scatter.inputs)
    if method is not None:
        known['scatterMethod'] = deepcopy(method)
    if when is not None:
        known['when'] = deepcopy(when)
    known.update({key: deepcopy(value) for key, value in others.items()})
    return known


def _requirements(workflow: ResolvedWorkflow, whens: list[Value]) -> dict[str, Value]:
    """The requirements the author wrote and the ones `workflow`'s calls, scatters, `when`s and step-input records
    imply, by class."""
    entries = [entry for step in workflow.steps for entry in step.inputs]
    value_from = [str(text) for entry in entries for key, text in own_source(entry.sealed) if key == 'valueFrom']
    requirements = {each.name: deepcopy(each.written) for each in workflow.needs if not each.hint}
    for requirement, needed in (
            ('SubworkflowFeatureRequirement', any(isinstance(step.run, ResolvedWorkflow) for step in workflow.steps)),
            ('ScatterFeatureRequirement',
             any(step.scatter is not None and step.scatter.inputs for step in workflow.steps)),
            ('InlineJavascriptRequirement',
             any(when is not None for when in whens) or any('$(' in text or '${' in text for text in value_from)),
            ('MultipleInputFeatureRequirement',
             any(len(entry.sources) > 1 or entry.merge is not None for entry in entries)),
            ('StepInputExpressionRequirement', bool(value_from))):
        # An authored body is kept; an authored `Class:` with no body is `{}`, as CWL needs.
        if needed and requirements.get(requirement) is None:
            requirements[requirement] = {}
    return dict(sorted(requirements.items()))


def _uses_edam(workflow: ResolvedWorkflow) -> bool:
    """Whether a `format:` of `workflow`'s inputs or outputs, or of a File in its job or a `default:`, is an `edam:`
    CURIE.

    The job and the defaults count because a runner reads their CURIEs against the workflow's `$namespaces`.
    """
    declarations: list[PortDeclaration] = [port.declaration for port in workflow.inputs]
    declarations += [port.declaration for port in workflow.outputs]
    formats = [declaration.format for declaration in declarations if declaration.has_format]
    formats += [found for declaration in declarations if declaration.has_default
                for found in _job_formats(write_value(declaration.default))]
    formats += [found for step in workflow.steps for entry in step.inputs for found in _job_formats(
        write_value(entry.default))]
    formats += [found for port in workflow.inputs if port.has_value for found in _job_formats(write_value(port.value))]
    return any(isinstance(text, str) and text.startswith(f'{EDAM_NAMESPACE[0]}:')
               for value in formats for text in (value if isinstance(value, list) else [value]))


def _job_formats(value: Value) -> list[Value]:
    """Every `format` a job value holds, at any depth: a File's, a File's in a list or a record."""
    match value:
        case dict():
            own = [value['format']] if 'format' in value else []
            return own + [found for item in value.values() for found in _job_formats(item)]
        case list():
            return [found for item in value for found in _job_formats(item)]
    return []
