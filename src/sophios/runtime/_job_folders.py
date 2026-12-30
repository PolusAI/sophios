"""Output folders written in place, named in the CWL job: cwltool and Toil make a folder only when the job names it."""
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from sophios import conventions
from sophios.doors.protocols import sanitize_ident
from sophios.kernel import abt, types

__all__ = ["name_folders_in_job"]


def name_folders_in_job(wf: abt.Workflow, given: Mapping[str, Any]) -> tuple[abt.Workflow, dict[str, Any]]:
    """`wf` with each folder written in place on a port a tool writes into made an input, and `given` naming it.

    The job gives each such input its folder's name as written; a value in `given` wins.
    """
    workflow, folders = _with_folder_inputs(wf)
    return workflow, folders | dict(given)


def _with_folder_inputs(wf: abt.Workflow) -> tuple[abt.Workflow, dict[str, str]]:
    """`wf` with its folders written in place made inputs, and each new input's bare folder name."""
    lifter = _Lifter({p.name for p in wf.inputs} | {b.var for b in wf.bindings})
    bindings = tuple(replace(b, expr=lifter.expr(b.expr, b.meta.step_id)) for b in wf.bindings)
    if not lifter.ports:
        return wf, {}
    return replace(wf, inputs=(*wf.inputs, *lifter.ports), bindings=bindings), lifter.folders


class _Lifter:
    """The new inputs of one workflow, and the folder name each carries."""

    def __init__(self, taken: set[str]) -> None:
        self.taken = taken
        self.ports: list[abt.PortDecl] = []
        self.folders: dict[str, str] = {}

    def add(self, hint: str, typ: types.Type, folder: str) -> abt.Var:
        """A new input of type `typ`, named from `hint` and free in the workflow, that carries `folder`."""
        base = sanitize_ident(hint)
        name = base
        count = 2
        while name in self.taken:
            name = f"{base}_{count}"
            count += 1
        self.taken.add(name)
        self.ports.append(abt.PortDecl(name, typ))
        self.folders[name] = folder
        return abt.Var(name)

    def expr(self, node: Any, step: str) -> Any:
        """`node` with every call in it lifted."""
        if isinstance(node, abt.CallExpr):
            return self.call(node, step)
        return abt.map_children(node, lambda child: self.expr(child, step))

    def call(self, call: abt.CallExpr, step: str) -> abt.CallExpr:
        """`call` with each folder written in place on a port its tool writes into given by a new input."""
        target = call.target
        args = [(name, self.expr(arg, step)) for name, arg in call.args]
        if isinstance(target, abt.Workflow):
            target, inner = _with_folder_inputs(target)
            for name, folder in inner.items():
                port_type = next(p.typ for p in target.inputs if p.name == name)
                args.append((name, self.add(name, port_type, folder)))
        elif isinstance(target, (abt.ExecTask, abt.ScriptTask)):
            writes_into = conventions.writable_output_dir_ports(target)
            port_types = {p.name: p.typ for p in target.inputs}
            for index, (name, arg) in enumerate(args):
                if name in writes_into and isinstance(arg, abt.Lit) and isinstance(arg.value, abt.DirVal):
                    args[index] = (name, self.add(f"{step}_{name}", port_types[name], arg.value.loc))
        return replace(call, target=target, args=tuple(args))
