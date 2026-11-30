"""The root inputs of a workflow that name a directory its tools write into."""

from __future__ import annotations


from .resolved import InputRef, ResolvedWorkflow, Through, tool_steps
from ..lang.subset import inputs_read
from ..lang.tools import Computed, Dirent, NeedKind, Staging, Text, ToolBody, ToolNode, Word
from ..lang.types import Directory, Type, Union, without_null


def output_target_inputs(view: ResolvedWorkflow) -> set[str]:
    """The root inputs of `view` that name an output-target Directory, at any depth of calls.

    A tool's input is one when the tool writes into it through a writable staged entry (a `Dirent`) and
    captures it as a Directory output. A root input is named when a step's such input takes it as a plain value
    through every call; a `Crossing` (a merge, pick, default or computed value) is not a plain root value, so it
    is left alone.
    """
    names: set[str] = set()
    for found in tool_steps(view):
        run = found.step.run
        if not isinstance(run, ToolNode):
            continue
        targets = _output_target_inputs(run)
        for port, sources in zip(found.step.inputs, found.sources, strict=True):
            if port.name in targets:
                names.update(source.ref.name for source in sources
                             if isinstance(source, Through) and isinstance(source.ref, InputRef))
    return names


def _output_target_inputs(run: ToolNode) -> set[str]:
    body = run.body()
    inputs = {each.name: each for each in body.inputs}
    writable_inputs = _writable_staged_inputs(body)
    target_inputs: set[str] = set()
    for output in body.outputs:
        if _is_directory(output.type) and output.capture is not None:
            for input_name in _names(output.capture.glob if output.capture.glob is not None
                                     else output.capture.unread_glob):
                if input_name in writable_inputs and input_name in inputs \
                        and _is_directory(inputs[input_name].type):
                    target_inputs.add(input_name)
    return target_inputs


def _names(text: Text | str | list[str] | None) -> tuple[str, ...]:
    """The inputs a word, or the text no word holds, refers to."""
    match text:
        case Word():
            return text.names
        case Computed():
            return inputs_read(text.text)
    return inputs_read(text)


def _writable_staged_inputs(body: ToolBody) -> set[str]:
    staging = body.need(NeedKind.STAGING)
    listing = staging.body.entries if staging is not None and isinstance(staging.body, Staging) else None
    return {name for entry in listing or () if isinstance(entry, Dirent) and entry.writable is True
            for name in _names(entry.entry)}


def _is_directory(value_type: Type) -> bool:
    """Whether a value of `value_type` may be a Directory, `null` aside."""
    inner, _ = without_null(value_type)
    members = inner.members if isinstance(inner, Union) else (inner,)
    return any(isinstance(member, Directory) for member in members)
