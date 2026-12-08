"""Full-strength quarantined 0.0.1 edge inference engine (benchmark parity with legacy inference)."""
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sophios import diagnostics
from sophios.kernel import abt, types

from .parse import diag_err

__all__ = [
    "ConverterSpec",
    "GraphEdge",
    "InferencePolicy",
    "LegacyGraph",
    "PortMeta",
    "StepNode",
    "infer_graph",
    "types_compatible",
]


@dataclass(frozen=True, slots=True)
class InferencePolicy:
    """Configuration controlling 0.0.1 legacy edge inference."""

    disabled: bool = False
    use_naming_conventions: bool = True
    renaming_conventions: tuple[tuple[str, str], ...] = (
        ("energy_", "edr_"),
        ("structure_", "tpr_"),
        ("traj_", "trr_"),
    )
    insert_steps_automatically: bool = False
    format_rules: tuple[tuple[str, str], ...] = ()
    strict: bool = False


@dataclass(frozen=True, slots=True)
class PortMeta:
    """Type, multi-format EDAM set, and leaf-origin metadata for one legacy step port."""

    name: str
    typ: types.Type
    formats: tuple[str, ...] = ()
    required: bool = True
    leaf_steps: tuple[tuple[str, int], ...] = ()
    leaf_port: str = ""
    span: diagnostics.SourceSpan | None = None

    @property
    def origin_port(self) -> str:
        """Leaf port name declared by the underlying tool."""
        return self.leaf_port or self.name


@dataclass(frozen=True, slots=True)
class ConverterSpec:
    """Resolved `insert_steps_automatically_*` tool or subworkflow available for auto-insertion."""

    name: str
    ref: str
    target: abt.Task | abt.Workflow
    inputs: tuple[PortMeta, ...]
    outputs: tuple[PortMeta, ...]


@dataclass(frozen=True, slots=True)
class GraphEdge:
    """Directed edge between two step indices inside one `LegacyGraph`."""

    src_index: int
    src_port: str
    dst_index: int
    dst_port: str
    inferred: bool = False
    span: diagnostics.SourceSpan | None = None


type ChildGraph = LegacyGraph | None


@dataclass(frozen=True, slots=True)
class StepNode:
    """Resolved step inside a `LegacyGraph` (leaf tool, subworkflow call, or synthesized converter)."""

    index: int
    step_id: str
    target: abt.Task | abt.Workflow
    inputs: tuple[PortMeta, ...]
    outputs: tuple[PortMeta, ...]
    scatter: tuple[str, ...] = ()
    scatter_method: str = "dotproduct"
    child: ChildGraph = None
    inference_rules: tuple[tuple[str, str], ...] = ()
    synthesized: bool = False
    span: diagnostics.SourceSpan | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class LegacyGraph:
    """Composed 0.0.1 workflow graph during linking, inference, and output promotion."""

    name: str
    path: str
    steps: tuple[StepNode, ...]
    explicit_edges: tuple[GraphEdge, ...]
    inferred_edges: tuple[GraphEdge, ...]
    bound_inputs: frozenset[tuple[int, str]]
    lifted_inputs: tuple[tuple[str, PortMeta, tuple[tuple[int, str], ...]], ...]
    promoted_outputs: tuple[tuple[str, int, str, PortMeta], ...]
    span: diagnostics.SourceSpan


def _unwrap_opt(typ: types.Type) -> types.Type:
    if isinstance(typ, types.SumT) and types.is_opt(typ):
        return typ.arms["Some"]
    return typ


def _layer_type(typ: types.Type, rank: int) -> types.Type:
    cur = typ
    for _ in range(rank):
        cur = types.ListT(cur)
    return cur


def _permits_format(typ: types.Type) -> bool:
    base = _unwrap_opt(typ)
    if isinstance(base, types.FileT):
        return True
    if isinstance(base, types.ListT):
        return _permits_format(base.elem)
    return False


def _input_rank(step: StepNode, port_name: str) -> int:
    return 1 if port_name in step.scatter else 0


def _output_rank(step: StepNode) -> int:
    if not step.scatter:
        return 0
    if step.scatter_method == "nested_crossproduct":
        return len(step.scatter)
    return 1


def types_compatible(sink_type: types.Type, source_type: types.Type) -> bool:
    """Check whether `source_type` can feed `sink_type` under 0.0.1 inference rules."""
    dst = _unwrap_opt(sink_type)
    src = _unwrap_opt(source_type)
    if isinstance(dst, types.AnyT) or isinstance(src, types.AnyT):
        return True
    if isinstance(dst, types.FileT) and isinstance(src, types.FileT):
        return True
    if isinstance(dst, types.DirT) and isinstance(src, types.DirT):
        return True
    if isinstance(dst, types.FloatT) and isinstance(src, types.IntT):
        return True
    if isinstance(dst, types.ListT) and isinstance(src, types.ListT):
        return types_compatible(dst.elem, src.elem)
    if isinstance(dst, types.RecordT) and isinstance(src, types.RecordT):
        return dst.fields.keys() == src.fields.keys() and all(
            types_compatible(dst.fields[k], src.fields[k]) for k in dst.fields
        )
    if isinstance(dst, types.SumT) and isinstance(src, types.SumT):
        return dst.arms.keys() == src.arms.keys() and all(
            types_compatible(dst.arms[k], src.arms[k]) for k in dst.arms
        )
    if isinstance(dst, types.SumT):
        return any(types_compatible(arm, src) for arm in dst.arms.values())
    return dst == src


def _formats_match(
    sink_formats: tuple[str, ...],
    source_formats: tuple[str, ...],
    source_type: types.Type,
) -> bool:
    if not sink_formats:
        return True
    if not source_formats:
        return not _permits_format(source_type)
    sink_set = set(sink_formats)
    return any(fmt in sink_set for fmt in source_formats)


def _strip_prefix(name: str, prefix: str) -> str:
    return name.replace(prefix, "")


def _named_matches(matches: list[PortMeta], sink: PortMeta, policy: InferencePolicy) -> list[PortMeta]:
    if not policy.use_naming_conventions:
        return []
    plain = _strip_prefix(sink.origin_port, "input_")
    renamed = plain
    for before, after in policy.renaming_conventions:
        renamed = renamed.replace(before, after)
    for wanted in (plain, renamed):
        paired = [port for port in matches if _strip_prefix(port.origin_port, "output_") == wanted]
        if paired:
            return paired
    return []


def _first_declared(matches: list[PortMeta]) -> PortMeta:
    """Given `matches` in reverse order, pick the first-declared port of the most recent leaf step."""
    leaf = matches[0].leaf_steps
    same_leaf = [m for m in matches if m.leaf_steps == leaf]
    return same_leaf[-1]


def _step_has_break_format(step: StepNode, policy: InferencePolicy) -> bool:
    local_breaks = {port for port, rule in step.inference_rules if rule == "break"}
    if local_breaks and any(out.name in local_breaks or out.origin_port in local_breaks for out in step.outputs):
        return True
    if not policy.format_rules:
        return False
    rules = dict(policy.format_rules)
    for out in step.outputs:
        for fmt in out.formats:
            if rules.get(fmt) == "break":
                return True
    return False


def _find_candidate(
    steps: Sequence[StepNode],
    position: int,
    sink: PortMeta,
    policy: InferencePolicy,
) -> tuple[tuple[int, PortMeta] | None, tuple[tuple[int, PortMeta], ...]]:
    """Scan upstream steps in reverse order for the winning source and any equal alternatives."""
    sink_step = steps[position]
    sink_type = _layer_type(sink.typ, _input_rank(sink_step, sink.name))
    chosen: tuple[int, PortMeta] | None = None
    alternatives: list[tuple[int, PortMeta]] = []

    for producer in reversed(steps[:position]):
        out_rank = _output_rank(producer)
        matches: list[PortMeta] = []
        for out in reversed(producer.outputs):
            out_type = _layer_type(out.typ, out_rank)
            if types_compatible(sink_type, out_type) and _formats_match(sink.formats, out.formats, out_type):
                matches.append(out)
        if matches and chosen is None:
            named = _named_matches(matches, sink, policy)
            winner = _first_declared(named or matches)
            chosen = (producer.index, winner)
            if len(named) != 1:
                alternatives.extend((producer.index, m) for m in matches if m is not winner)
        elif matches:
            alternatives.extend((producer.index, m) for m in matches)
        if _step_has_break_format(producer, policy):
            break

    return chosen, tuple(alternatives)


def _make_converter_node(steps: Sequence[StepNode], spec: ConverterSpec) -> StepNode:
    next_index = max((s.index for s in steps), default=0) + 1
    return StepNode(
        index=next_index,
        step_id=spec.name,
        target=spec.target,
        inputs=spec.inputs,
        outputs=spec.outputs,
        synthesized=True,
    )


def _converter_reads(
    steps: Sequence[StepNode],
    position: int,
    converter: StepNode,
    policy: InferencePolicy,
) -> list[tuple[PortMeta, tuple[tuple[int, PortMeta] | None, tuple[tuple[int, PortMeta], ...]]]]:
    """Match a converter's required inputs against non-synthesized upstream steps only."""
    upstream = [s for s in steps[:position] if not s.synthesized]
    return [
        (port, _find_candidate([*upstream, converter], len(upstream), port, policy))
        for port in converter.inputs
        if port.required
    ]


def _qualifying_converters(
    steps: Sequence[StepNode],
    position: int,
    sink: PortMeta,
    converters: Sequence[ConverterSpec],
    policy: InferencePolicy,
) -> list[StepNode]:
    if not policy.insert_steps_automatically or not converters:
        return []
    qualifying: list[StepNode] = []
    for spec in converters:
        node = _make_converter_node(steps, spec)
        reads = _converter_reads(steps, position, node, policy)
        if not any(fed is not None for _, (fed, _) in reads):
            continue
        chosen, _ = _find_candidate([*steps[:position], node, steps[position]], position + 1, sink, policy)
        if chosen is not None and chosen[0] == node.index:
            qualifying.append(node)
    return qualifying


def _repeated_steps(graph: LegacyGraph) -> set[tuple[str, int]]:
    counts = Counter(step.step_id for step in graph.steps)
    found = {(step.step_id, step.index) for step in graph.steps if counts[step.step_id] > 1}
    for step in graph.steps:
        if step.child is not None:
            found.update(_repeated_steps(step.child))
    return found


def _spell_port(
    step_path: tuple[tuple[str, int], ...],
    port_name: str,
    repeated: set[tuple[str, int]],
) -> str:
    parts = [f"{name}@{idx}" if (name, idx) in repeated else name for name, idx in step_path]
    return f"{'/'.join(parts)}.{port_name}"


def _leaf_sinks(step: StepNode, port_name: str) -> tuple[tuple[str, int], ...]:
    if step.child is None:
        return ((step.step_id, step.index),)
    step_by_idx = {s.index: s for s in step.child.steps}
    leaves: dict[tuple[str, int], None] = {}
    for lifted_name, _, targets in step.child.lifted_inputs:
        if lifted_name != port_name:
            continue
        for sub_idx, sub_port in targets:
            sub_step = step_by_idx.get(sub_idx)
            if sub_step is not None:
                for leaf in _leaf_sinks(sub_step, sub_port):
                    leaves[leaf] = None
    return tuple(leaves) or ((step.step_id, step.index),)


def _underlying_output(step: StepNode, port: PortMeta) -> tuple[tuple[tuple[str, int], ...], str]:
    path = ((step.step_id, step.index), *port.leaf_steps)
    return path, port.origin_port


def _refuse_duplicates(
    graph: LegacyGraph,
    edges: list[GraphEdge],
    diags: list[diagnostics.Diagnostic],
    repeated: set[tuple[str, int]],
) -> list[GraphEdge]:
    """Refuse inferred edges when two inputs of one leaf tool step read the same leaf output without format evidence."""
    step_map = {s.index: s for s in graph.steps}
    in_map = {(s.index, p.name): p for s in graph.steps for p in s.inputs}
    out_map = {(s.index, p.name): p for s in graph.steps for p in s.outputs}

    groups: dict[tuple[tuple[str, int], tuple[tuple[tuple[str, int], ...], str]], list[tuple[PortMeta, GraphEdge]]] = {}
    for edge in (*graph.explicit_edges, *edges):
        src_step = step_map.get(edge.src_index)
        dst_step = step_map.get(edge.dst_index)
        src_port = out_map.get((edge.src_index, edge.src_port))
        dst_port = in_map.get((edge.dst_index, edge.dst_port))
        if src_step is None or dst_step is None or src_port is None or dst_port is None:
            continue
        src_origin = _underlying_output(src_step, src_port)
        for leaf in _leaf_sinks(dst_step, dst_port.name):
            groups.setdefault((leaf, src_origin), []).append((dst_port, edge))

    refused: set[GraphEdge] = set()
    for (leaf, src_origin), members in groups.items():
        if len(members) < 2 or not any(e.inferred for _, e in members):
            continue
        src_formats = {
            fmt
            for _, e in members
            if (sp := out_map.get((e.src_index, e.src_port))) is not None
            for fmt in sp.formats
        }
        if src_formats and all(src_formats & set(dst_p.formats) for dst_p, _ in members):
            continue
        inferred = [(dst_p, e) for dst_p, e in members if e.inferred]
        if refused.issuperset(e for _, e in inferred):
            continue
        refused.update(e for _, e in inferred)
        src_label = _spell_port(src_origin[0], src_origin[1], repeated)
        sink_labels = [
            _spell_port(((step_map[e.dst_index].step_id, e.dst_index),), dst_p.origin_port, repeated)
            for dst_p, e in members
        ]
        first_port, first_edge = inferred[0]
        diags.append(
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E208,
                f"{', '.join(sink_labels[:-1])} and {sink_labels[-1]} would read the same output {src_label}",
                fix="Bind each input explicitly with `!&`/`!*` or declare disambiguating file formats.",
                span=first_edge.span or first_port.span or graph.span,
                locator=diagnostics.Locator(graph.name, leaf[0], first_port.origin_port),
            )
        )
    return [e for e in edges if e not in refused]


def _check_unbound_scatter(
    graph: LegacyGraph,
    bound: set[tuple[int, str]],
    diags: list[diagnostics.Diagnostic],
) -> None:
    for step in graph.steps:
        for port_name in step.scatter:
            if (step.index, port_name) not in bound:
                diags.append(
                    diag_err(
                        diagnostics.Code.E204,
                        f"Scattered input {port_name!r} on step {step.step_id!r} is unbound",
                        f"Bind {port_name!r} in `in:` or remove it from `scatter:`.",
                        step.span or graph.span,
                    )
                )


def infer_graph(
    graph: LegacyGraph,
    policy: InferencePolicy,
    converters: Sequence[ConverterSpec] = (),
) -> tuple[LegacyGraph, tuple[diagnostics.Diagnostic, ...]]:
    """Run legacy edge inference across one `LegacyGraph` level, returning updated graph and E208/E204 diagnostics."""
    diags: list[diagnostics.Diagnostic] = []
    if policy.disabled:
        bound = set(graph.bound_inputs) | {(e.dst_index, e.dst_port) for e in graph.explicit_edges}
        _check_unbound_scatter(graph, bound, diags)
        return graph, tuple(diags)

    steps = list(graph.steps)
    inferred_edges = list(graph.inferred_edges)
    lifted = list(graph.lifted_inputs)
    bound = set(graph.bound_inputs) | {(e.dst_index, e.dst_port) for e in graph.explicit_edges}
    choices: list[tuple[StepNode, PortMeta, tuple[int, PortMeta], int]] = []
    existing_lifted_names = {name for name, _, _ in lifted}

    def lift_input(step: StepNode, port: PortMeta) -> None:
        base = f"{step.step_id}~{port.name}"
        cand = base
        suffix = 2
        while cand in existing_lifted_names:
            cand = f"{base}_{suffix}"
            suffix += 1
        existing_lifted_names.add(cand)
        lifted_meta = replace(
            port,
            name=cand,
            typ=_layer_type(port.typ, _input_rank(step, port.name)),
            leaf_steps=((step.step_id, step.index), *port.leaf_steps),
            leaf_port=port.origin_port,
        )
        lifted.append((cand, lifted_meta, ((step.index, port.name),)))
        bound.add((step.index, port.name))

    def link_port(step: StepNode, port: PortMeta, chosen: tuple[int, PortMeta] | None, others: int) -> None:
        if chosen is not None:
            src_idx, src_port = chosen
            inferred_edges.append(GraphEdge(src_idx, src_port.name, step.index,
                                  port.name, True, port.span or step.span))
            bound.add((step.index, port.name))
            if others > 0:
                choices.append((step, port, chosen, others))
            return
        lift_input(step, port)

    pos = 0
    while pos < len(steps):
        step = steps[pos]
        for port in step.inputs:
            if (step.index, port.name) in bound or not port.required:
                continue
            chosen, alternatives = _find_candidate(steps, pos, port, policy)
            others = len(alternatives)
            if chosen is None:
                fitting = _qualifying_converters(steps, pos, port, converters, policy)
                if fitting:
                    conv = fitting[0]
                    for conv_port, (fed, guesses) in _converter_reads(steps, pos, conv, policy):
                        link_port(conv, conv_port, fed, len(guesses))
                    steps.insert(pos, conv)
                    pos += 1
                    chosen, alternatives = _find_candidate(steps, pos, port, policy)
                    others = len(alternatives) + len(fitting) - 1
            link_port(step, port, chosen, others)
        pos += 1

    updated = replace(
        graph,
        steps=tuple(steps),
        lifted_inputs=tuple(lifted),
        bound_inputs=frozenset(bound),
    )
    repeated = _repeated_steps(updated)
    inferred_edges = _refuse_duplicates(updated, inferred_edges, diags, repeated)
    wired_sinks = {(e.dst_index, e.dst_port) for e in inferred_edges}
    step_map = {s.index: s for s in updated.steps}

    for step, port, (src_idx, src_port), others in choices:
        if (step.index, port.name) not in wired_sinks:
            continue
        src_step = step_map[src_idx]
        src_path = ((src_step.step_id, src_step.index), *src_port.leaf_steps)
        dst_label = _spell_port(((step.step_id, step.index),), port.origin_port, repeated)
        src_label = _spell_port(src_path, src_port.origin_port, repeated)
        fit = f"{others} {'other fits' if others == 1 else 'others fit'}"
        loc = diagnostics.Locator(updated.name, step.step_id, port.origin_port)
        if policy.strict:
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E208,
                    f"{dst_label} <- {src_label} was guessed ({fit})",
                    fix="Write an explicit `!&`/`!*` edge to disambiguate.",
                    span=port.span or step.span or updated.span,
                    locator=loc,
                )
            )
        else:
            diags.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.NOTE,
                    diagnostics.Code.E208,
                    f"{dst_label} <- {src_label} ({fit})",
                    span=port.span or step.span or updated.span,
                    locator=loc,
                )
            )

    final_bound = set(graph.bound_inputs) | {(e.dst_index, e.dst_port)
                                             for e in (*graph.explicit_edges, *inferred_edges)}
    for _, _, targets in lifted:
        final_bound.update(targets)
    _check_unbound_scatter(updated, final_bound, diags)

    promoted = list(updated.promoted_outputs)
    if not promoted:
        seen_names: set[str] = set()
        for step in updated.steps:
            out_rank = _output_rank(step)
            for out in step.outputs:
                base_out = f"s{step.index}_{step.step_id}_{out.name}"
                cand = base_out
                suffix = 2
                while cand in seen_names:
                    cand = f"{base_out}_{suffix}"
                    suffix += 1
                seen_names.add(cand)
                promoted_meta = replace(
                    out,
                    name=cand,
                    typ=_layer_type(out.typ, out_rank),
                    leaf_steps=((step.step_id, step.index), *out.leaf_steps),
                    leaf_port=out.origin_port,
                )
                promoted.append((cand, step.index, out.name, promoted_meta))

    final_graph = replace(
        updated,
        inferred_edges=tuple(inferred_edges),
        promoted_outputs=tuple(promoted),
        bound_inputs=frozenset(final_bound),
    )
    return final_graph, tuple(diags)
