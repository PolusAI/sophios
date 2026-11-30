"""A tool written in `.wic` as the neutral tool node: the plan its lines mean (`lang.wic_tool`) laid over the CWL its
document carries beside them, which the CWL reader reads."""
from dataclasses import replace
from functools import cache
from typing import Any, Final

from ...lang.diagnostics import Diagnostics
from ...lang.nodes import Port, ToolDocument
from ...lang.tools import (
    Capture, Container, Need, NeedKind, Placement, Staging, ToolBody, ToolInput, ToolNode, ToolOutput,
)
from ...lang.types import Atom, spell
from ...lang.wic_tool import Line, Plan, read
from .loader import Process, Written
from .tool import BodyItems, Items, beside, command, laid, namespaces, read_input, read_output, sealed_node, tool_port

_STAGED: Final = 'InitialWorkDirRequirement'
_JAVASCRIPT: Final = 'InlineJavascriptRequirement'


def _written_port(port: Port, line: Line | None) -> dict[str, Any]:
    """The fields an output port writes of the CWL: its own, with the type its line says unless it writes one."""
    if line is None:
        return dict(port.fields)
    return {'type': spell(Atom.DIRECTORY if line.directory else Atom.FILE)} | dict(port.fields)


def _merged(read: tuple[ToolInput, Items, Items], slot: Placement | None) -> tuple[ToolInput, Items]:
    """An input as the CWL beside the lines says it, with where the line places it over its own binding; and its
    foreign items."""
    found, own, placed = read
    if slot is None:
        return found, (*own, *placed)
    placement, placed = laid(found.placement, placed, slot)
    return replace(found, placement=placement), (*own, *placed)


def _place(document: ToolDocument, section: str, name: str, found: list[Need]) -> str:
    """Where a requirement a line adds is written: its class in a mapping, its index in a list."""
    return name if isinstance(dict(document.passthrough).get(section), dict) else str(len(found))


def _needs(document: ToolDocument, plan: Plan, own: tuple[Need, ...]) -> tuple[Need, ...]:
    """What the CWL beside the lines asks for, with what the lines ask for added to it, as they are added to the CWL
    in each section: requirements first, then hints."""
    requirements = [need for need in own if not need.hint]
    hints = [need for need in own if need.hint]
    if plan.resources is not None:
        requirements.append(Need(_place(document, 'requirements', 'ResourceRequirement', requirements),
                                 'ResourceRequirement', False, NeedKind.RESOURCES, True, plan.resources))
    if plan.script is not None:
        for index, need in enumerate(requirements):
            if need.name == _STAGED:
                assert isinstance(need.body, Staging)
                requirements[index] = replace(need, body=Staging((*(need.body.entries or ()), plan.script)))
                break
        else:
            requirements.append(Need(_place(document, 'requirements', _STAGED, requirements), _STAGED, False,
                                     NeedKind.STAGING, True, Staging((plan.script,))))
    if plan.javascript:
        requirements.append(Need(_place(document, 'requirements', _JAVASCRIPT, requirements), _JAVASCRIPT, False,
                                 NeedKind.OTHER))
    if document.docker is not None:
        hints.append(Need(_place(document, 'hints', 'DockerRequirement', hints), 'DockerRequirement', True,
                          NeedKind.CONTAINER, True, Container(document.docker, None)))
    return (*requirements, *hints)


def _output(process: Process, port: Port, line: Line | None) -> tuple[ToolOutput, Items]:
    """An output as the CWL beside the lines says it, with what its line collects in place of its binding; and its
    foreign items."""
    found, own, captured = read_output(process, port.name, _written_port(port, line))
    if line is None:
        return found, (*own, *captured)
    return replace(found, capture=Capture(line.stream, line.glob)), own


def _body(document: ToolDocument, plan: Plan, process: Process, written: Written) -> tuple[ToolBody, BodyItems]:
    """The body of the tool: its lines over the CWL beside them, which `process` is; and its foreign items."""
    own, items = command(process, written)
    slots = dict(plan.placed)
    inputs = [_merged(read_input(process, port.name, dict(port.fields)), slots.get(port.name))
              for port in document.inputs]
    outputs = [_output(process, port, line) for port, line in zip(document.outputs, plan.outputs)]
    body = replace(
        own, base=plan.base[0] if len(plan.base) == 1 else plan.base or None,
        arguments=(*plan.arguments, *own.arguments),
        inputs=tuple(found for found, _ in inputs),
        outputs=tuple(found for found, _ in outputs),
        needs=_needs(document, plan, own.needs))
    return body, replace(items, inputs=tuple(item for _, each in inputs for item in each),
                         outputs=tuple(item for _, each in outputs for item in each))


def wic_node(document: ToolDocument, run_path: str) -> ToolNode:
    """The tool `document` says, whose body is read when a target asks."""
    plan = read(document, Diagnostics())  # a tool the parse accepted

    @cache
    def load() -> tuple[Process, Written]:
        return beside(document.passthrough, run_path)

    return ToolNode(
        run_path,
        tuple(tool_port(port.name, dict(port.fields), output=False) for port in document.inputs),
        tuple(tool_port(port.name, _written_port(port, line), output=True)
              for port, line in zip(document.outputs, plan.outputs)),
        False, namespaces(dict(document.passthrough).get('$namespaces')), document,
        *sealed_node((), lambda: _body(document, plan, *load())))
