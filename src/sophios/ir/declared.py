"""Steps that declare a run beside the workflow rather than a process in it.

A step that runs `ADAPTER` is taken out of the graph before Link and Infer see it,
so it is never emitted and inference never wires it. What it binds is carried as
written, unread: only the runner that runs such a declaration reads it.
"""
from dataclasses import dataclass, replace
from typing import Final

from ..lang.nodes import InputValue
from ..lang.spans import SourceSpan
from .types import StepNode, WorkflowGraph

#: The name a declaration step runs.
ADAPTER: Final = 'cwl_subinterpreter'


@dataclass(frozen=True, slots=True)
class RunDeclaration:
    """One declaration step, as its author wrote it."""

    #: The name of the workflow the step sits in.
    document: str
    step: str
    index: int
    #: Each input the step binds, by port name, as its binding wrote it.
    inputs: tuple[tuple[str, InputValue], ...]
    span: SourceSpan | None = None


def is_declaration(step: StepNode) -> bool:
    """Whether `step` runs `ADAPTER`, by its resolved identity."""
    return step.run.name == ADAPTER


def extract(graph: WorkflowGraph) -> tuple[WorkflowGraph, tuple[RunDeclaration, ...]]:
    """`graph` without its declaration steps, at every depth, and the declarations they make."""
    found: list[RunDeclaration] = []
    steps = []
    for step in graph.steps:
        if not is_declaration(step):
            steps.append(step)
            continue
        inputs = tuple((str(binding.sink.port), binding.value) for binding in step.bindings)
        found.append(RunDeclaration(graph.name, step.id.name, step.id.index, inputs, step.span))
    children = []
    for child in graph.children:
        extracted, nested = extract(child)
        children.append(extracted)
        found.extend(nested)
    if len(steps) == len(graph.steps) and not found:
        return graph, ()
    return replace(graph, steps=tuple(steps), children=tuple(children)), tuple(found)
