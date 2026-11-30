"""Ranks, requiredness and boundary declarations of the ports of a process interface."""
from collections.abc import Callable
from dataclasses import replace

from ..lang.types import BoundaryDeclaration, PortDeclaration, ScatterMethod, layered, optional
from .types import DerivedName, Port, PortName, StepNode, WorkflowGraph


def required(declaration: PortDeclaration | None) -> bool:
    """Whether a port must be given a value: no non-null default, not optional."""
    return declaration is None or not (
        (declaration.has_default and declaration.default is not None)
        or optional(declaration.type))


def input_rank(step: StepNode, port: PortName) -> int:
    """The array layers a value feeding `port` of `step` carries: one per time
    `scatter:` names the port."""
    return step.scatter.ports.count(port) if step.scatter is not None else 0


def output_rank(step: StepNode) -> int:
    """The array layers `step`'s scatter adds to each of its outputs: none
    without scatter, one per scattered port for `nested_crossproduct`, else one."""
    if step.scatter is None or not step.scatter.ports:
        return 0
    return len(step.scatter.ports) if step.scatter.method is ScatterMethod.nested_crossproduct else 1


def written_order(graph: WorkflowGraph) -> Callable[[PortName], tuple[int, int]]:
    """The key the CWL target orders `graph`'s boundary names by: the written names, then each name exposing one
    of the graph's own steps, in step order. A name relayed from a step nested further down exposes none of them,
    and sorts with the written names."""
    positions = {step.id: index for index, step in enumerate(graph.steps)}

    def key(name: PortName) -> tuple[int, int]:
        if isinstance(name, DerivedName) and name.step in positions:
            return (1, positions[name.step])
        return (0, 0)
    return key


def feeding_declaration(step: StepNode, port: Port) -> BoundaryDeclaration:
    """The workflow input bound straight into input `port` of `step`."""
    return boundary_declaration(port, input_rank(step, port.id.port))


def produced_declaration(step: StepNode, port: Port) -> BoundaryDeclaration:
    """The workflow output promoted from output `port` of `step`."""
    return boundary_declaration(port, output_rank(step))


def boundary_declaration(port: Port, rank: int) -> BoundaryDeclaration:
    """`port` as a workflow boundary may state it, `rank` array layers deep.

    Every boundary a phase derives from a step's port is built here, so a
    promoted port emits the same valid CWL whichever phase promoted it.
    `feeding_declaration` and `produced_declaration` supply the rank of a
    port on the step itself; Link composes one across nested scatters.

    Args:
        port (Port): A step's port.
        rank (int): The array layers the boundary adds to the port's type.

    Returns:
        BoundaryDeclaration: The port's declaration reduced to what a
        workflow boundary may say, its type layered.
    """
    declaration = port.declaration or PortDeclaration(port.type, shorthand=True)
    inside = ('items',) * rank
    kept = {name for name, _ in declaration.kept}
    sealed = declaration.sealed
    if sealed is not None:
        sealed = replace(sealed, items=tuple(item for item in sealed.items if item.name in kept))
    return BoundaryDeclaration(replace(
        declaration, type=layered(declaration.type, rank), passthrough=declaration.kept, shorthand=False, default=None,
        has_default=False, unread=tuple(replace(item, path=(*inside, *item.path)) for item in declaration.unread),
        sealed=sealed, schemas=declaration.schemas if rank == 0 else None))
