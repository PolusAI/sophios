"""The construct table: what a back door answers for each construct of the resolved view, and the one pass that asks.

A back door is a `BackDoor`: one required field per construct, each a `Lower`, an `Expand` or a `Refuse`. `apply`
expands first, then lowers every node and collects every refusal, so what a target refuses and what it lowers are one
walk. Nothing here knows a target.
"""
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Generic, TypeAlias, TypeVar

from ..lang.diagnostics import Diagnostic, Locator, Severity, SophiosError
from ..lang.error_codes import SophiosErrorCode
from ..lang.needs import Inherited
from ..lang.spans import SourceSpan
from ..lang.tools import BodyKind, Dirent, Need, NeedKind, Placement, Staging, ToolBody, Variables
from ..lang.types import PortDeclaration
from ..lang.unread import ForeignKind, UnreadField
from .policy import RunPolicy
from .refusals import NotLowered
from .resolved import ResolvedStep, ResolvedWorkflow, StepInput, WorkflowInput, WorkflowOutput

N = TypeVar('N')
P = TypeVar('P')


@dataclass(frozen=True, slots=True)
class Refusals:
    """What a `Lower` refuses of its node: each problem, an error diagnostic with its code and fix."""

    diagnostics: tuple[Diagnostic, ...]


#: What a back door makes of one node.
Pieces: TypeAlias = tuple[P, ...]
#: A node's lowering: its pieces, or what it refuses of it. It never raises.
Lower: TypeAlias = Callable[[N], Pieces[P] | Refusals]


@dataclass(frozen=True, slots=True)
class Expand:
    """Rewrites a step that holds the construct into the steps that take its place, none of which may hold it: `apply`
    raises `ValueError` on a rewrite that leaves the construct, a defect of the back door, not of the workflow."""

    rewrite: Callable[[ResolvedStep], tuple[ResolvedStep, ...]]


@dataclass(frozen=True, slots=True)
class Refuse:
    """The target does not run the construct: the code it reports and what the author can do instead."""

    code: SophiosErrorCode
    fix: str


@dataclass(frozen=True, slots=True, kw_only=True)
class BackDoor(Generic[P]):
    """A target's answer for every construct of the view: the closed list, each field required."""

    #: Each input and output of the root workflow.
    workflow_input: Lower[WorkflowInput, P] | Refuse
    workflow_output: Lower[WorkflowOutput, P] | Refuse
    #: A step that calls a workflow, which holds that workflow's own inputs and outputs.
    call: Lower[ResolvedStep, P] | Refuse
    tool_step: Lower[ResolvedStep, P] | Refuse
    #: Each step input: its sources, `merge`, `pick` and `default`.
    edge: Lower[StepInput, P] | Refuse
    #: A step's scatter, `dotproduct`, `flat_crossproduct` or `nested_crossproduct`.
    scatter: Lower[ResolvedStep, P] | Expand | Refuse
    #: A step's `when`, in the safe subset.
    when: Lower[ResolvedStep, P] | Refuse
    #: A tool step under a run policy that tolerates partial failure; run-wide, so no rewrite of the step removes it.
    tolerate: Lower[ResolvedStep, P] | Refuse
    #: A tool body that is a command line.
    command: Lower[ToolBody, P] | Refuse
    container: Lower[Need, P] | Refuse
    environment: Lower[Need, P] | Refuse
    staging: Lower[Need, P] | Refuse
    resources: Lower[Need, P] | Refuse
    accelerator: Lower[Need, P] | Refuse
    network: Lower[Need, P] | Refuse
    shell: Lower[Need, P] | Refuse
    inert: Lower[UnreadField, P] | Refuse
    expression: Lower[UnreadField, P] | Refuse
    tool_feature: Lower[UnreadField, P] | Refuse
    process: Lower[UnreadField, P] | Refuse


@dataclass(frozen=True, slots=True)
class Key:
    """A node of the view: its construct (a `BackDoor` field), the qualified step it belongs to (None for the root
    workflow's own), and its name there; a foreign item's is its path there, `run.inputs.a.placement.loadContents`."""

    construct: str
    step: str | None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class AppliedView(Generic[P]):
    """The view as expanded, and the pieces its back door lowered each node into, by node."""

    view: ResolvedWorkflow
    pieces: Mapping[Key, Pieces[P]]


@dataclass(slots=True)
class _Found(Generic[P]):
    """What the walk has collected so far."""

    pieces: dict[Key, list[P]] = field(default_factory=dict)
    refused: list[Diagnostic] = field(default_factory=list)


def apply(view: ResolvedWorkflow, backdoor: BackDoor[P]) -> AppliedView[P] | NotLowered:
    """`view` lowered by `backdoor`: its scatters expanded, if the table says so, then every node lowered; else one
    `NotLowered` holding every refusal. It raises only on an `Expand` that leaves its construct."""
    expanded = view
    if isinstance(backdoor.scatter, Expand):
        expanded = _unscattered(expanded, backdoor.scatter)
    found: _Found[P] = _Found()
    _workflow(expanded, None, backdoor, found)
    if found.refused:
        return NotLowered(found.refused)
    return AppliedView(expanded, {key: tuple(pieces) for key, pieces in found.pieces.items()})


def _unscattered(workflow: ResolvedWorkflow, expand: Expand) -> ResolvedWorkflow:
    """`workflow` with each scattered step, at any depth, replaced by what `expand` makes of it."""
    steps: list[ResolvedStep] = []
    for step in workflow.steps:
        if isinstance(step.run, ResolvedWorkflow):
            step = replace(step, run=_unscattered(step.run, expand))
        if step.scatter is not None:
            steps.extend(expand.rewrite(step))
        else:
            steps.append(step)
    return replace(workflow, steps=tuple(steps))


def _ask(entry: Lower[N, P] | Expand | Refuse, node: N, key: Key, message: str, span: SourceSpan | None,
         found: _Found[P]) -> None:
    """Record what `entry` answers for `node`, each refusal where its node is; an `Expand` asked means its rewrite left
    the construct."""
    if isinstance(entry, Expand):
        raise ValueError(f'{key.construct} of step {key.step!r} is still in the view its Expand rewrote')
    locator = Locator(step=key.step) if key.step is not None else None
    if isinstance(entry, Refuse):
        found.refused.append(Diagnostic(Severity.ERROR, entry.code, message, span, locator, entry.fix))
        return
    answer = entry(node)
    if isinstance(answer, Refusals):
        found.refused.extend(replace(each, span=each.span or span, locator=each.locator or locator)
                             for each in answer.diagnostics)
    else:
        found.pieces.setdefault(key, []).extend(answer)


def _named(construct: str, name: str | None) -> str:
    """What a refusal of a construct says when the table refuses it whole."""
    subject = f' {name}' if name is not None else ''
    return f'{construct.replace("_", " ")}{subject}: the target does not run it'


def _workflow(workflow: ResolvedWorkflow, owner: str | None, backdoor: BackDoor[P], found: _Found[P]) -> None:
    """Ask about `workflow`, the root when `owner` is None; a called workflow's own inputs and outputs are its call's,
    which the `call` entry reads, and only their foreign items are asked about here, under `run` of the call."""
    place = 'workflow'
    if owner is not None:
        place = 'run'
    for given in workflow.inputs:
        if owner is None:
            key = Key('workflow_input', owner, given.name)
            _ask(backdoor.workflow_input, given, key, _named(key.construct, given.name), given.span, found)
        _foreign(_declared(f'{place}.inputs.{given.name}', given.declaration), owner, given.span, backdoor, found)
    for output in workflow.outputs:
        if owner is None:
            key = Key('workflow_output', owner, output.name)
            _ask(backdoor.workflow_output, output, key, _named(key.construct, output.name), output.span, found)
        _foreign(_declared(f'{place}.outputs.{output.name}', output.declaration), owner, output.span, backdoor, found)
    _foreign(_own(place, workflow.unread, workflow.needs), owner, workflow.span, backdoor, found)
    for step in workflow.steps:
        _step(step, workflow.policy, backdoor, found)


#: A foreign item and where it is written, as a path from its step (or from its workflow, for the workflow's own).
_Placed: TypeAlias = tuple[str, UnreadField]


def _declared(place: str, declaration: PortDeclaration) -> Iterator[_Placed]:
    for item in declaration.refused:
        yield place, item
    for index, schema in enumerate(declaration.schemas):
        for item in schema:
            yield f'{place}.schemas.{index}', item


def _own(place: str, unread: tuple[UnreadField, ...], needs: tuple[Inherited, ...]) -> Iterator[_Placed]:
    """The foreign items of a workflow's or a step's own keys and of the needs it writes, each need by its position."""
    for item in unread:
        yield place, item
    for index, need in enumerate(needs):
        for item in need.unread:
            yield f'{place}.needs.{index}', item


def _step(step: ResolvedStep, policy: RunPolicy, backdoor: BackDoor[P], found: _Found[P]) -> None:
    name = step.name
    _foreign(_own('step', step.unread, step.needs), name, step.span, backdoor, found)
    for port in step.inputs:
        _ask(backdoor.edge, port, Key('edge', name, port.name), _named('edge', port.name), port.span, found)
        _foreign(((f'inputs.{port.name}', item) for item in port.unread), name, port.span, backdoor, found)
    if step.scatter is not None:
        _ask(backdoor.scatter, step, Key('scatter', name), _named('scatter', None), step.span, found)
    if step.condition is not None:
        _ask(backdoor.when, step, Key('when', name), _named('when', None), step.span, found)
    if isinstance(step.run, ResolvedWorkflow):
        _ask(backdoor.call, step, Key('call', name), _named('call', None), step.span, found)
        _workflow(step.run, name, backdoor, found)
        return
    _ask(backdoor.tool_step, step, Key('tool_step', name), _named('tool_step', None), step.span, found)
    if policy.partial_failure:
        _ask(backdoor.tolerate, step, Key('tolerate', name), _named('tolerate', None), step.span, found)
    try:
        body = step.run.body(step.inherited)
    except SophiosError as refused:
        found.refused.extend(refused.diagnostics)
        return
    if body.kind is BodyKind.COMMAND:
        _ask(backdoor.command, body, Key('command', name), _named('command', None), step.span, found)
    for kind in NeedKind:
        need = body.need(kind)
        entry = _need_entry(backdoor, kind)
        if need is not None and entry is not None:
            _ask(entry, need, Key(kind.value, name), _named(kind.value, need.name), step.span, found)
    _foreign(_body_fields(body), name, step.span, backdoor, found)


def _need_entry(backdoor: BackDoor[P], kind: NeedKind) -> Lower[Need, P] | Refuse | None:
    """The field that answers a need of `kind`; None for OTHER, whose refusal, if any, is a foreign item."""
    match kind:
        case NeedKind.CONTAINER:
            return backdoor.container
        case NeedKind.ENVIRONMENT:
            return backdoor.environment
        case NeedKind.STAGING:
            return backdoor.staging
        case NeedKind.RESOURCES:
            return backdoor.resources
        case NeedKind.ACCELERATOR:
            return backdoor.accelerator
        case NeedKind.NETWORK:
            return backdoor.network
        case NeedKind.SHELL:
            return backdoor.shell
        case NeedKind.OTHER:
            return None


def _body_fields(body: ToolBody) -> Iterator[_Placed]:
    """Every foreign item of a tool body, its needs' included, each at its path under `run`; a need's is its
    position among the body's needs, which tells a requirement from a hint of its class and from an inherited one."""
    for item in body.unread:
        yield 'run', item
    for port in body.inputs:
        place = f'run.inputs.{port.name}'
        for item in port.unread:
            yield place, item
        for index, schema in enumerate(port.schemas):
            for item in schema:
                yield f'{place}.schemas.{index}', item
        if port.placement is not None:
            for item in port.placement.unread:
                yield f'{place}.placement', item
    for index, argument in enumerate(body.arguments):
        if isinstance(argument, Placement):
            for item in argument.unread:
                yield f'run.arguments.{index}', item
    for output in body.outputs:
        place = f'run.outputs.{output.name}'
        for item in output.unread:
            yield place, item
        if output.capture is not None:
            for item in output.capture.unread:
                yield f'{place}.capture', item
    for index, need in enumerate(body.needs):
        yield from _need_fields(f'run.needs.{index}', need)


def _need_fields(place: str, need: Need) -> Iterator[_Placed]:
    for item in need.unread:
        yield place, item
    if need.refusal is not None:
        yield place, need.refusal
    if isinstance(need.body, Variables):
        for variable in need.body.entries:
            for item in variable.unread:
                yield f'{place}.variables.{variable.name}', item
    if isinstance(need.body, Staging):
        for index, entry in enumerate(need.body.entries or ()):
            if isinstance(entry, Dirent):
                for item in entry.unread:
                    yield f'{place}.staging.{index}', item


def _foreign(items: Iterable[_Placed], owner: str | None, span: SourceSpan | None, backdoor: BackDoor[P],
             found: _Found[P]) -> None:
    for place, item in items:
        construct, entry = _foreign_entry(backdoor, item.kind)
        key = Key(construct, owner, f'{place}.{item.name}')
        _ask(entry, item, key, f'{item.owner} {item.name}: {item.note}', span, found)


def _foreign_entry(backdoor: BackDoor[P], kind: ForeignKind) -> tuple[str, Lower[UnreadField, P] | Refuse]:
    match kind:
        case ForeignKind.INERT:
            return 'inert', backdoor.inert
        case ForeignKind.EXPRESSION:
            return 'expression', backdoor.expression
        case ForeignKind.TOOL_FEATURE:
            return 'tool_feature', backdoor.tool_feature
        case ForeignKind.PROCESS:
            return 'process', backdoor.process
