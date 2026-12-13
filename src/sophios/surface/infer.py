"""Stage-2a edge inference for 0.2.0 `.wic` and `sophios.api.python` workflows.

Shared across both front doors inside `surface/elaborate.py`:
  1. Direct lexical-scope scan (loop items -> prior steps newest-first -> workflow inputs),
     stopping after any producer whose output format triggers a configured `break` rule.
  2. Exact/rich type rank beats untyped/widened rank; within the nearest producer, specific
     port-name pairing settles ties silently while generic untyped path names keep `E208` notes.
  3. Bare scalars (`Int`, `Float`, `Bool`, `String`) match silently on name pair and work as
     a last resort with an `E208` note (hard error under `strict=True`) when names differ.
  4. Depth-1 converter synthesis over explicit `converters` (multi-input, non-chaining).
  5. Whole-step duplicate-sink guard refusing to wire two inputs of one step to the same
     output without positive rich-type or format evidence (`E208` error).
"""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sophios import diagnostics
from sophios.kernel import abt, statics, types

__all__ = [
    "CandidateMatch",
    "ConverterMatch",
    "EdgeRecord",
    "InferencePolicy",
    "OutputPort",
    "Producer",
    "StepOrigin",
    "check_duplicate_sinks",
    "compat_rank",
    "find_candidate",
    "find_converter",
    "has_positive_type_evidence",
    "is_bare_scalar",
    "is_rich_type",
    "is_untyped_path",
    "make_guess_diagnostic",
]

type CoerceFn = Callable[[abt.Expr, types.Type, types.Type], abt.Expr | None]

_GENERIC_PATH_NAMES: Final[frozenset[str]] = frozenset({
    "file",
    "files",
    "dir",
    "dirs",
    "directory",
    "folder",
    "path",
    "paths",
    "in",
    "out",
    "input",
    "output",
    "data",
})


@dataclass(frozen=True, slots=True)
class InferencePolicy:
    """Configuration controlling 0.2.0 edge inference across `.wic`, Python, and CLI."""

    disabled: bool = False
    strict: bool = False
    use_naming_conventions: bool = True
    renaming_conventions: tuple[tuple[str, str], ...] = ()
    insert_steps_automatically: bool = False
    format_rules: tuple[tuple[str, str], ...] = ()
    converters: tuple[abt.Task | abt.Workflow, ...] = ()


@dataclass(frozen=True, slots=True)
class StepOrigin:
    """Source span and inferred-port metadata carried on `StepMeta.origin`."""

    span: diagnostics.SourceSpan | None = None
    inferred_ports: frozenset[str] = frozenset()
    synthesized: bool = False


@dataclass(frozen=True, slots=True)
class OutputPort:
    """One candidate output port exposed by a producer in lexical scope."""

    port_name: str
    typ: types.Type
    expr: abt.Expr
    canonical_key: tuple[str, str]
    label: str


@dataclass(frozen=True, slots=True)
class Producer:
    """One upstream step, `each:` loop item, or workflow input in lexical scope."""

    producer_id: str
    outputs: tuple[OutputPort, ...]
    synthesized: bool = False
    is_input: bool = False


@dataclass(frozen=True, slots=True)
class CandidateMatch:
    """Winning upstream output plus ambiguity and fallback metadata for one sink port."""

    producer: Producer
    port: OutputPort
    expr: abt.Expr
    alternatives: tuple[OutputPort, ...]
    bare_scalar_fallback: bool = False


@dataclass(frozen=True, slots=True)
class ConverterMatch:
    """Winning depth-1 converter synthesis plan for one unbound sink port."""

    target: abt.Task | abt.Workflow
    input_matches: tuple[tuple[abt.PortDecl, CandidateMatch], ...]
    output_port: str
    output_type: types.Type
    extra_converters: int


@dataclass(frozen=True, slots=True)
class EdgeRecord:
    """One resolved step-input edge checked by the duplicate-sink guard."""

    dst_port: str
    dst_type: types.Type
    canonical_key: tuple[str, str]
    src_type: types.Type
    src_label: str
    inferred: bool
    span: diagnostics.SourceSpan | None = None


def _unwrap_list_opt(typ: types.Type) -> types.Type:
    cur = typ
    while True:
        if isinstance(cur, types.ListT):
            cur = cur.elem
        elif isinstance(cur, types.SumT) and types.is_opt(cur):
            cur = cur.arms["Some"]
        else:
            return cur


def is_bare_scalar(typ: types.Type) -> bool:
    """Return True iff `typ` (unwrapping `List`/`Opt`) is a bare primitive scalar."""
    base = _unwrap_list_opt(typ)
    return isinstance(base, (types.BoolT, types.IntT, types.FloatT, types.StringT))


def is_untyped_path(typ: types.Type) -> bool:
    """Return True iff `typ` (unwrapping `List`/`Opt`) is an unformatted `File` or `Dir`."""
    base = _unwrap_list_opt(typ)
    if isinstance(base, types.FileT):
        return base.fmt is None and base.enc is None and not base.companions
    if isinstance(base, types.DirT):
        return base.fmt is None and base.of is None
    return False


def is_rich_type(typ: types.Type) -> bool:
    """Return True iff `typ` carries domain format, companion, record, enum, or sum structure."""
    base = _unwrap_list_opt(typ)
    if isinstance(base, types.FileT):
        return base.fmt is not None or base.enc is not None or bool(base.companions)
    if isinstance(base, types.DirT):
        return base.fmt is not None or base.of is not None
    return isinstance(base, (types.RecordT, types.SumT, types.MapT))


def has_positive_type_evidence(src_type: types.Type, dst_type: types.Type) -> bool:
    """Return True iff both `src_type` and `dst_type` carry positive domain format/structure."""
    return is_rich_type(src_type) and is_rich_type(dst_type)


def compat_rank(
    src_expr: abt.Expr,
    src_type: types.Type,
    dst_type: types.Type,
    coerce_fn: CoerceFn,
) -> tuple[int, abt.Expr] | None:
    """Check if `src_type` can feed `dst_type`, returning `(rank, coerced_expr)` or `None`.

    Rank `0` = exact type or rich refinement (e.g. `File(fmt, comps)` -> `File(fmt)`).
    Rank `1` = untyped `File`/`Dir`, widening (`Int -> Float`), `T -> Opt(T)`, or `Any -> Any`.
    """
    if isinstance(dst_type, types.AnyT) != isinstance(src_type, types.AnyT):
        return None
    if isinstance(dst_type, types.FileT) and isinstance(src_type, types.FileT):
        if dst_type.fmt is not None and src_type.fmt != dst_type.fmt:
            return None
        if dst_type.enc is not None and src_type.enc != dst_type.enc:
            return None
        if not dst_type.companions.issubset(src_type.companions):
            return None
    coerced = coerce_fn(src_expr, src_type, dst_type)
    if coerced is None:
        return None
    if src_type == dst_type:
        if is_untyped_path(dst_type) or isinstance(_unwrap_list_opt(dst_type), types.AnyT):
            return 1, coerced
        return 0, coerced
    if types.refines(src_type, dst_type) and is_rich_type(dst_type):
        return 0, coerced
    return 1, coerced


def _strip_io_prefix(name: str, prefix: str) -> str:
    return name.removeprefix(prefix)


def _named_matches(
    matches: Sequence[tuple[OutputPort, abt.Expr]],
    sink_name: str,
    sink_type: types.Type,
    policy: InferencePolicy,
) -> tuple[list[tuple[OutputPort, abt.Expr]], bool, bool]:
    """Match sink/source port names, returning `(hits, matched_by_name, silences_siblings)`."""
    if not policy.use_naming_conventions:
        return [], False, False
    plain = _strip_io_prefix(sink_name, "input_")
    renamed = plain
    for before, after in policy.renaming_conventions:
        renamed = renamed.replace(before, after)
    targets = (plain,) if renamed == plain else (plain, renamed)
    for wanted in targets:
        paired = [item for item in matches if _strip_io_prefix(item[0].port_name, "output_") == wanted]
        if paired:
            generic = is_untyped_path(sink_type) and wanted.lower() in _GENERIC_PATH_NAMES
            silences = len(paired) == 1 and not generic
            return paired, True, silences
    return [], False, False


def _formats_of(typ: types.Type) -> tuple[str, ...]:
    base = _unwrap_list_opt(typ)
    if isinstance(base, (types.FileT, types.DirT)) and base.fmt is not None:
        return (base.fmt,)
    return ()


def _producer_has_break(producer: Producer, policy: InferencePolicy) -> bool:
    if not policy.format_rules or producer.is_input:
        return False
    rules = dict(policy.format_rules)
    for out in producer.outputs:
        for fmt in _formats_of(out.typ):
            if rules.get(fmt) == "break":
                return True
    return False


def find_candidate(
    producers: Sequence[Producer],
    sink_name: str,
    sink_type: types.Type,
    policy: InferencePolicy,
    coerce_fn: CoerceFn,
) -> CandidateMatch | None:
    """Scan `producers` newest-first for the winning upstream source of `sink_name`."""
    per_producer: list[tuple[int, Producer, list[tuple[int, OutputPort, abt.Expr]]]] = []
    for idx, producer in enumerate(producers):
        hits: list[tuple[int, OutputPort, abt.Expr]] = []
        for out in producer.outputs:
            ranked = compat_rank(out.expr, out.typ, sink_type, coerce_fn)
            if ranked is not None:
                hits.append((ranked[0], out, ranked[1]))
        if hits:
            per_producer.append((idx, producer, hits))
        if _producer_has_break(producer, policy):
            break

    if not per_producer:
        return None

    best_rank = min(rank for _, _, hits in per_producer for rank, _, _ in hits)
    ranked_producers: list[tuple[Producer, list[tuple[OutputPort, abt.Expr]]]] = []
    for _, producer, hits in per_producer:
        best_hits = [(out, expr) for rank, out, expr in hits if rank == best_rank]
        if best_hits:
            ranked_producers.append((producer, best_hits))

    win_producer, win_hits = ranked_producers[0]
    named, matched_by_name, silences_siblings = _named_matches(win_hits, sink_name, sink_type, policy)
    chosen_pool = named or win_hits
    win_port, win_expr = chosen_pool[0]

    alternatives: list[OutputPort] = []
    if not silences_siblings:
        alternatives.extend(out for out, _ in win_hits if out is not win_port)
    for _, earlier_hits in ranked_producers[1:]:
        alternatives.extend(out for out, _ in earlier_hits)

    bare_fallback = is_bare_scalar(sink_type) and not matched_by_name
    return CandidateMatch(
        producer=win_producer,
        port=win_port,
        expr=win_expr,
        alternatives=tuple(alternatives),
        bare_scalar_fallback=bare_fallback,
    )


def _target_output_ports(target: abt.Task | abt.Workflow) -> tuple[tuple[str, types.Type], ...]:
    if isinstance(target, abt.Workflow):
        res = statics.check_workflow(target)
        return tuple((name, res.output_types[name]) for name, _ in target.outputs if name in res.output_types)
    return tuple((out.name, out.typ) for out in target.outputs)


def find_converter(
    producers: Sequence[Producer],
    sink_name: str,
    sink_type: types.Type,
    policy: InferencePolicy,
    coerce_fn: CoerceFn,
) -> ConverterMatch | None:
    """Find a depth-1 converter from `policy.converters` whose inputs bind to non-synthesized producers."""
    if not policy.insert_steps_automatically or not policy.converters:
        return None
    non_synth = [p for p in producers if not p.synthesized]
    if not non_synth:
        return None

    qualifying: list[tuple[int, ConverterMatch]] = []
    for conv in policy.converters:
        req_inputs = [
            port for port in conv.inputs if port.default is None and not (isinstance(port.typ, types.SumT) and types.is_opt(port.typ))
        ]
        if not req_inputs:
            continue
        bound_inputs: list[tuple[abt.PortDecl, CandidateMatch]] = []
        ok = True
        for port in req_inputs:
            cand = find_candidate(non_synth, port.name, port.typ, policy, coerce_fn)
            if cand is None:
                ok = False
                break
            bound_inputs.append((port, cand))
        if not ok or not bound_inputs:
            continue

        conv_outs = _target_output_ports(conv)
        out_hits: list[tuple[int, str, types.Type]] = []
        for oname, otyp in conv_outs:
            ranked = compat_rank(abt.Var("_conv"), otyp, sink_type, coerce_fn)
            if ranked is not None:
                out_hits.append((ranked[0], oname, otyp))
        if not out_hits:
            continue

        best_rank = min(rank for rank, _, _ in out_hits)
        best_outs = [(oname, otyp) for rank, oname, otyp in out_hits if rank == best_rank]
        out_ports = [
            (OutputPort(oname, otyp, abt.Var("_conv"), ("_conv", oname), f"{conv.name}.{oname}"), abt.Var("_conv"))
            for oname, otyp in best_outs
        ]
        named, _, _ = _named_matches(out_ports, sink_name, sink_type, policy)
        chosen_out = (named or out_ports)[0][0]
        qualifying.append(
            (
                best_rank,
                ConverterMatch(
                    target=conv,
                    input_matches=tuple(bound_inputs),
                    output_port=chosen_out.port_name,
                    output_type=chosen_out.typ,
                    extra_converters=0,
                ),
            )
        )

    if not qualifying:
        return None
    best_conv_rank = min(rank for rank, _ in qualifying)
    winners = [match for rank, match in qualifying if rank == best_conv_rank]
    first = winners[0]
    return ConverterMatch(
        target=first.target,
        input_matches=first.input_matches,
        output_port=first.output_port,
        output_type=first.output_type,
        extra_converters=len(winners) - 1,
    )


def make_guess_diagnostic(
    workflow_name: str,
    step_name: str,
    dst_port: str,
    src_label: str,
    *,
    others: int,
    bare_scalar_fallback: bool,
    strict: bool,
    span: diagnostics.SourceSpan | None,
) -> diagnostics.Diagnostic | None:
    """Build an `E208` NOTE (or ERROR under `strict=True`) when an inferred edge was a guess."""
    reasons: list[str] = []
    if others > 0:
        reasons.append(f"{others} {'other fits' if others == 1 else 'others fit'}")
    if bare_scalar_fallback:
        reasons.append("bare scalar fallback; name differs")
    if not reasons:
        return None
    detail = "; ".join(reasons)
    loc = diagnostics.Locator(workflow_name, step_name, dst_port)
    if strict:
        return diagnostics.Diagnostic(
            diagnostics.Severity.ERROR,
            diagnostics.Code.E208,
            f"{step_name}.{dst_port} <- {src_label} was guessed ({detail})",
            fix="Bind the intended upstream output explicitly in `in:`.",
            span=span,
            locator=loc,
        )
    return diagnostics.Diagnostic(
        diagnostics.Severity.NOTE,
        diagnostics.Code.E208,
        f"{step_name}.{dst_port} <- {src_label} ({detail})",
        span=span,
        locator=loc,
    )


def check_duplicate_sinks(
    workflow_name: str,
    step_name: str,
    edges: Sequence[EdgeRecord],
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
) -> frozenset[str]:
    """Refuse inferred edges when >=2 inputs of one step read the same output without type/format evidence."""
    groups: dict[tuple[str, str], list[EdgeRecord]] = {}
    for edge in edges:
        groups.setdefault(edge.canonical_key, []).append(edge)

    refused_ports: set[str] = set()
    for members in groups.values():
        if len(members) < 2 or not any(edge.inferred for edge in members):
            continue
        if all(has_positive_type_evidence(edge.src_type, edge.dst_type) for edge in members):
            continue
        inferred = [edge for edge in members if edge.inferred]
        refused_ports.update(edge.dst_port for edge in inferred)
        sink_labels = [f"{step_name}.{edge.dst_port}" for edge in members]
        first = inferred[0]
        diags.append(
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E208,
                f"{', '.join(sink_labels[:-1])} and {sink_labels[-1]} would read the same output {first.src_label}",
                fix="Bind each input explicitly or declare disambiguating file formats.",
                span=first.span or span,
                locator=diagnostics.Locator(workflow_name, step_name, first.dst_port),
            )
        )
    return frozenset(refused_ports)
