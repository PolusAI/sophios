"""The entry workflow's channels: each tool step, at any depth, its calls flattened, as the channel of its tasks, its
process called on them, and the channel of each output it gathers.

Every value is one item of a value channel: a step's own, its tasks' outputs gathered in task order, a list when it
scatters. A step's inputs are combined into one row; a scatter makes a task of each element, or combination of
elements, of the scattered inputs; a `when` decides each task, and a task it skips gives none, `[]`, on every output.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field

from ...ir.backdoor import AppliedView, Key
from ...ir.resolved import (
    Crossing, InputRef, OutputRef, Ref, ResolvedStep, StepInput, Through, ToolStep, tool_steps,
)
from ...lang.nodes import Value
from ...lang.subset import Expr
from ...lang.tools import ToolNode
from ...lang.types import Array, Atom, Merge, Pick, ScatterMethod, Type, lists, optional, without_null
from . import groovy
from .condition import decided
from .names import PROCESS_RESERVED, distinct, identifier
from .pieces import Carried, Command, Param, Piece, Taken
from .process import INDEX, tolerated


def param_channel(name: str, param: Param) -> str:
    """The value channel of the parameter `name`: its value, a path or paths made files, or none, `[]`."""
    if param.value is None:
        return 'channel.value([])'
    if param.carried is Carried.PATHS:
        return f'channel.value(params.{name}.collect {{ entry -> file(entry, glob: false, checkIfExists: true) }})'
    if param.carried is Carried.VALUE:
        return f'channel.value(params.{name})'
    return f'channel.value(file(params.{name}, glob: false, checkIfExists: true))'


def row(channels: list[str]) -> str:
    """A channel whose one item is the list of the one value of each of `channels`, each boxed so that `combine`
    does not splice a list value into the row."""
    if not channels:
        return 'channel.value([])'
    boxed = [f'{channel}.map {{ sophios_value -> [sophios_value] }}' for channel in channels]
    combined = boxed[0]
    for each in boxed[1:]:
        combined = f'{combined}.combine({each})'
    return combined


def _taken(taken: Taken, label: str) -> str:
    """The Groovy that takes an output's value of the files a task emits for it, `files`; `label`, a Groovy string,
    names the output in a failure."""
    match taken:
        case Taken.ONE:
            return f'sophiosOne(files, {label})'
        case Taken.FIRST:
            return 'files[0]'
        case Taken.TEXT:
            return f'sophiosContents(files, {label})'


def _in_a_task(step: ResolvedStep, port: StepInput) -> Type:
    """The type of a step input's value in one task: one element of it where the step scatters it."""
    scattered = step.scatter.inputs if step.scatter is not None else ()
    if port.name in scattered and isinstance(port.type, Array) and port.type.items is not None:
        return port.type.items
    return port.type


def _of_values(type_: Type) -> bool:
    """Whether `type_` is a list of items that are each a value: none of them optional, or a list, which may be
    empty."""
    inner = without_null(type_)[0]
    if not isinstance(inner, Array) or inner.items is None:
        return False
    return not optional(inner.items) and not lists(inner.items)


def _numbers(step: ResolvedStep) -> set[str]:
    """The inputs a step's `when` reads as numbers: each an int or a float in every task. A parameter holds a float
    as its text, so only its type says it is one."""
    return {port.name for port in step.inputs if _in_a_task(step, port) in (Atom.INT, Atom.FLOAT)}


def levels(step: ResolvedStep) -> int:
    """The list levels a step gathers each output of its tasks into: one for each scattered input under
    `nested_crossproduct`, else one where it scatters, else none."""
    if step.scatter is None:
        return 0
    if step.scatter.method is ScatterMethod.nested_crossproduct and len(step.scatter.inputs) > 1:
        return len(step.scatter.inputs)
    return 1


def _producers(tool: ToolStep) -> set[str]:
    """The tool steps whose outputs `tool`, or a call it sits in, reads."""
    sources = [*tool.sources]
    for bound in tool.call_sources:
        sources.extend(bound)
    return {found.ref.step for each in sources for found in each
            if isinstance(found, Through) and isinstance(found.ref, OutputRef)}


@dataclass(slots=True)
class Wiring:
    """The entry workflow's lines as they are written: what it reads of the applied view, the identifier of each
    process and parameter, and the channel each tool step's output is gathered into."""

    applied: AppliedView[Piece]
    processes: Mapping[str, str]
    commands: Mapping[str, Command]
    #: Each workflow input's parameter, by input.
    inputs: Mapping[str, str]
    #: Each step input's default's parameter, by step and input.
    defaults: Mapping[tuple[str, str], str]
    tools: Mapping[str, ToolStep]
    gathered: dict[tuple[str, str], str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, applied: AppliedView[Piece]) -> 'Wiring':
        """The wiring of every tool step of `applied`'s view, at any depth: its process, its command, and the
        parameters of the workflow inputs and of each step input's default, `<step>~<input>`."""
        tools = [tool for tool in tool_steps(applied.view) if isinstance(tool.step.run, ToolNode)]
        commands: dict[str, Command] = {}
        for tool in tools:
            lowered = next((piece for piece in applied.pieces.get(Key('command', tool.step.name), ())
                            if isinstance(piece, Command)), None)
            assert lowered is not None  # a tool step's body is a command line, or apply refused it
            if applied.view.policy.partial_failure:
                lowered = tolerated(lowered, applied.view.policy.success_codes)
            commands[tool.step.name] = lowered
        inputs = distinct(port.name for port in applied.view.inputs)
        defaulted = [(tool.step.name, port.name) for tool in tools for port in tool.step.inputs if port.has_default]
        made = distinct((f'{step}~{port}' for step, port in defaulted), taken=inputs.values())
        defaults = {(step, port): made[f'{step}~{port}'] for step, port in defaulted}
        processes = distinct((tool.step.name for tool in tools), reserved=PROCESS_RESERVED)
        return cls(applied, processes, commands, inputs, defaults, {tool.step.name: tool for tool in tools})

    def ordered(self) -> list[ToolStep]:
        """The tool steps, each after the tool steps it, or a call it sits in, reads an output of, else in their
        order."""
        after = {name: _producers(tool) for name, tool in self.tools.items()}
        ordered: list[ToolStep] = []
        while len(ordered) < len(self.tools):
            done = {tool.step.name for tool in ordered}
            ordered.append(next(tool for name, tool in self.tools.items() if name not in done and after[name] <= done))
        return ordered

    def values(self) -> dict[str, Value]:
        """Each workflow input's and default's value that is not none, by its parameter."""
        values: dict[str, Value] = {}
        for given in self.applied.view.inputs:
            param = self.param(Key('workflow_input', None, given.name))
            if param.value is not None:
                values[self.inputs[given.name]] = param.value
        for (step, port), name in self.defaults.items():
            param = self.param(Key('edge', step, port))
            if param.value is not None:
                values[name] = param.value
        return values

    def folders(self, tool: ToolStep) -> set[str]:
        """The parameters a tool step's output folders are: a workflow input fed to one as it is."""
        found: set[str] = set()
        for port, sources in zip(tool.step.inputs, tool.sources):
            refs = [each.ref for each in sources if isinstance(each, Through)]
            if port.name in self.commands[tool.step.name].folders and len(refs) == 1 and isinstance(refs[0], InputRef):
                found.add(self.inputs[refs[0].name])
        return found

    def source(self, ref: Ref) -> str:
        """The channel of a root workflow input, or of a tool step's output, which is gathered already."""
        if isinstance(ref, InputRef):
            return param_channel(self.inputs[ref.name], self.param(Key('workflow_input', None, ref.name)))
        return self.gathered[(ref.step, ref.port)]

    def param(self, key: Key) -> Param:
        param = next((piece for piece in self.applied.pieces.get(key, ()) if isinstance(piece, Param)), None)
        assert param is not None  # every workflow input, and every step input's default, is lowered to its Param
        return param

    def listed(self, ref: Ref) -> bool:
        """Whether the value of `ref` is a list, which `merge_flattened` takes the elements of."""
        if isinstance(ref, InputRef):
            given = next(port for port in self.applied.view.inputs if port.name == ref.name)
            return lists(given.declaration.type)
        producer = self.tools[ref.step].step
        assert isinstance(producer.run, ToolNode)
        output = next(port for port in producer.run.outputs if port.name == ref.port)
        return producer.scatter is not None or lists(output.declaration.type)

    def may_be_none(self, step: ResolvedStep, port: StepInput, sources: tuple[Through | Crossing, ...]) -> bool:
        """Whether partial failure may leave the value of a step's input in a task none, `[]`: a tool step's output
        feeds it, and it is not a list, or is that output of one task as it is, which is none when it holds no file,
        as cwltool makes an optional list that globs nothing."""
        outputs = [found.ref for found in sources if isinstance(found, Through) and isinstance(found.ref, OutputRef)]
        if not outputs:
            return False
        if not lists(_in_a_task(step, port)):
            return True
        if len(sources) != 1 or port.merge is not None or port.pick is not None:
            return False
        scattered = step.scatter is not None and port.name in step.scatter.inputs
        return self.none_levels(outputs[0]) == (1 if scattered else 0)

    def none_levels(self, ref: OutputRef) -> int:
        """Under partial failure, the list levels of a tool step's output above which an empty list is none: none
        where a call it sits in may be skipped whole, else one for each level it gathers its tasks into."""
        producer = self.tools[ref.step]
        if self.gates(producer):
            return 0
        return levels(producer.step)

    def gates(self, tool: ToolStep) -> list[str]:
        """Under partial failure, the channels of the inputs each call `tool` sits in requires that may be none, which
        its row carries after its own inputs: CWL skips a whole call that lacks one."""
        if not self.applied.view.policy.partial_failure:
            return []
        gates: list[str] = []
        for call, bound in zip(tool.calls, tool.call_sources):
            for port, sources in zip(call.inputs, bound):
                refs = [found.ref for found in sources if isinstance(found, Through)]
                if port.name in call.required_inputs and refs and self.may_be_none(call, port, sources):
                    gates.append(self.source(refs[0]))
        return gates

    def awaited(self, tool: ToolStep, gates: list[str]) -> list[str]:
        """Under partial failure, the values a task needs to run: those of its own required inputs that may be none,
        then its row's `gates`, as CWL skips a step, or a whole call, that lacks one."""
        if not self.applied.view.policy.partial_failure:
            return []
        step = tool.step
        values: list[str] = []
        for position, (port, sources) in enumerate(zip(step.inputs, tool.sources)):
            if port.name in step.required_inputs and self.may_be_none(step, port, sources):
                values.append(f'sophios_job[{position + 1}]')
        for position in range(len(gates)):
            values.append(f'sophios_job[{len(step.inputs) + position + 1}]')
        return values

    def edge(self, step: ResolvedStep, port: StepInput, refs: list[Ref]) -> str:
        """The channel of a step input's value: its sources joined, merged and picked as it says, then its default
        where that is none."""
        defaulted = port.has_default
        channels = [self.source(ref) for ref in refs]
        if defaulted:
            name = self.defaults[(step.name, port.name)]
            channels.append(param_channel(name, self.param(Key('edge', step.name, port.name))))
        if not refs and not defaulted:
            return 'channel.value([])'
        if len(channels) == 1 and port.merge is None and port.pick is None:
            return channels[0]
        arrays = ', '.join('true' if self.listed(ref) else 'false' for ref in refs)
        merge = groovy.string(port.merge.value) if isinstance(port.merge, Merge) else 'null'
        pick = groovy.string(port.pick.value) if isinstance(port.pick, Pick) else 'null'
        label = groovy.string(f'{step.name}/{port.name}')
        flag = 'true' if defaulted else 'false'
        return (f'{row(channels)}.map {{ sophios_values -> '
                f'sophiosStepInput({label}, sophios_values, [{arrays}], {merge}, {pick}, {flag}) }}')

    def step(self, number: int, tool: ToolStep) -> None:
        """The lines of one tool step: its row, its tasks, its process called on them, and each output gathered."""
        step = tool.step
        own = f'sophios_{number}'
        refs = [[found.ref for found in sources if isinstance(found, Through)] for sources in tool.sources]
        channels = [self.edge(step, port, found) for port, found in zip(step.inputs, refs)]
        names = [port.name for port in step.inputs]
        scattered = [names.index(name) for name in step.scatter.inputs] if step.scatter is not None else []
        method = ScatterMethod.dotproduct.value
        if step.scatter is not None and isinstance(step.scatter.method, ScatterMethod) and len(scattered) > 1:
            method = step.scatter.method.value
        positions = '[' + ', '.join(str(position) for position in scattered) + ']'
        gates = self.gates(tool)
        awaiting = self.awaited(tool, gates)
        self.lines.append(f'    {own}_row = {row([*channels, *gates])}')
        self.lines.append(f'    {own}_jobs = {own}_row.flatMap {{ sophios_row -> sophiosJobs(sophios_row, {positions}, '
                          f'{groovy.string(method)}, {groovy.string(step.name)}) }}')
        if scattered:
            self.lines.append(f'    {own}_shape = {own}_row.map {{ sophios_row -> sophiosShape(sophios_row, '
                              f'{positions}, {groovy.string(method)}) }}')
        if scattered and gates:
            # A skipped call gives none for the list of a scatter in it, not a list of a none for each task.
            called = ' && '.join(f'(sophios_row[{len(names) + position}] != [] && '
                                 f'sophios_row[{len(names) + position}] != null)' for position in range(len(gates)))
            self.lines.append(f'    {own}_called = {own}_row.map {{ sophios_row -> {called} }}')
        tasks = f'{own}_jobs'
        condition = step.condition.expr if step.condition is not None else None
        branched = condition is not None or bool(awaiting)
        if branched:
            self.lines.extend(self.branch(own, step, condition, awaiting, names))
            tasks = f'{own}_branch.run'
        self.lines.extend(self.call(own, step, tasks, names))
        for index, output in enumerate(self.commands[step.name].outputs):
            label = groovy.string(f'output {step.name}/{output.name}')
            directory = 'true' if output.directory else 'false'
            # A path output takes a file or a folder alike; cwltool fails an output whose match is of another class.
            # cwltool orders the matches by their file URIs, each byte a URI encodes as `%XX`, as Python quotes it.
            channel = (f'{self.processes[step.name]}.out.{output.emit}.map {{ sophios_task, files -> '
                       f'[sophios_task, sophiosClassed(sophiosGlobOrder(files), {directory}, {label})] }}')
            if output.taken is not None:
                taken = _taken(output.taken, label)
                channel += f'.map {{ sophios_task, files -> [sophios_task, {taken}] }}'
            if branched:
                channel += f'.mix({own}_branch.skip.map {{ sophios_job -> [sophios_job[0], []] }})'
            channel += '.toList()'
            if scattered:
                channel += (f'.map {{ sophios_rows -> [sophios_rows] }}.combine({own}_shape.map {{ sophios_shape -> '
                            '[sophios_shape] }).map { sophios_pair -> sophiosGathered(sophios_pair[0], sophios_pair[1]) }')
                if gates:
                    channel += (f'.map {{ sophios_list -> [sophios_list] }}.combine({own}_called)'
                                '.map { sophios_pair -> sophios_pair[1] ? sophios_pair[0] : [] }')
            else:
                channel += '.map { sophios_rows -> sophiosGathered(sophios_rows, []) }'
            self.gathered[(step.name, output.name)] = f'{own}_out{index}'
            self.lines.append(f'    {own}_out{index} = {channel}')

    def branch(self, own: str, step: ResolvedStep, condition: Expr | None, awaiting: list[str],
               names: list[str]) -> list[str]:
        """The lines that split a step's tasks into those it runs and those it skips: a task runs once each value in
        `awaiting` is there, and then only when its `when` holds."""
        values = {name: f'sophios_job[{position + 1}]' for position, name in enumerate(names)}
        tests = [f'({value} != [] && {value} != null)' for value in awaiting]
        if condition is not None:
            tests.append(decided(condition, values, _numbers(step), f'step {step.name}: when {step.quoted_when}'))
        return [f'    {own}_branch = {own}_jobs.branch {{ sophios_job ->',
                f"        run: {' && '.join(tests)}", '        skip: true', '    }']

    def call(self, own: str, step: ResolvedStep, tasks: str, names: list[str]) -> list[str]:
        """The lines that give each task's values to the process's inputs, in its order, and call it: an input no
        step input feeds, or one fed none, takes its default; one the tool requires, fed none, or a list of values
        holding a none, stops the run, as cwltool fails the job."""
        command = self.commands[step.name]
        assert isinstance(step.run, ToolNode)
        declared = {port.name: port.declaration.type for port in step.run.inputs}
        lines = [f'    {own}_args = {tasks}.multiMap {{ sophios_job ->', f'        {INDEX}: sophios_job[0]']
        for port, default in zip(command.ports, command.defaults):
            if port not in names:
                value = default
            elif default == '[]' and port in step.required_inputs:
                fed = f'sophios_job[{names.index(port) + 1}]'
                label = groovy.string(f'step {step.name}: input {port}')
                listed = 'true' if _of_values(declared[port]) else 'false'
                value = f'sophiosRequired({fed}, {label}, {listed})'
            elif default == '[]':
                value = f'sophios_job[{names.index(port) + 1}]'
            else:
                fed = f'sophios_job[{names.index(port) + 1}]'
                value = f'({fed} == [] || {fed} == null) ? {default} : {fed}'
            lines.append(f'        {identifier(port)}: {value}')
        lines.append('    }')
        arguments = [f'{own}_args.{INDEX}', *(f'{own}_args.{identifier(port)}' for port in command.ports)]
        lines.append(f'    {self.processes[step.name]}({", ".join(arguments)})')
        return lines
