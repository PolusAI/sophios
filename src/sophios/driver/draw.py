"""Graphviz DOT projection over Kernel `abt.Workflow` (`--graphviz` and `Workflow.draw`)."""
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import TypedDict

import graphviz

from sophios.kernel import abt

__all__ = ["GraphOptions", "GraphSettings", "draw_workflow", "options_from_settings"]


class GraphSettings(TypedDict):
    """CLI `--graph_*` configuration dictionary."""

    graph_label_edges: bool
    graph_label_stepname: bool
    graph_inline_depth: int
    graph_dark_theme: bool


@dataclass(frozen=True, slots=True)
class GraphOptions:
    """Typed rendering options for `draw_workflow`.

    Attributes:
        dark_theme: Use white foreground text and lines for dark backgrounds.
        label_edges: Annotate edges with source output port names.
        label_stepname: Label nodes with qualified step identifiers instead of titles.
        inline_depth: Maximum subworkflow nesting depth expanded inline as subgraphs.
        background: Explicit Graphviz background color (defaults to transparent).
    """

    dark_theme: bool = False
    label_edges: bool = False
    label_stepname: bool = False
    inline_depth: int = sys.maxsize
    background: str | None = None


type _Producer = tuple[str, str | None, bool]


def options_from_settings(settings: GraphSettings, *, background: str | None = None) -> GraphOptions:
    """Convert CLI `GraphSettings` into `GraphOptions`."""
    return GraphOptions(
        dark_theme=bool(settings["graph_dark_theme"]),
        label_edges=bool(settings["graph_label_edges"]),
        label_stepname=bool(settings["graph_label_stepname"]),
        inline_depth=int(settings["graph_inline_depth"]),
        background=background,
    )


def _dot_label(text: str) -> str:
    return text.replace("\n", "\\n")


def _fg(opts: GraphOptions) -> str:
    return "white" if opts.dark_theme else "black"


def _explicit_color(opts: GraphOptions) -> str:
    return "lightskyblue" if opts.dark_theme else "blue"


def _extract_projected_port(expr: abt.Expr, step_var: str) -> str | None:
    match expr:
        case abt.FieldExpr(abt.Var(v), port) if v == step_var:
            return port
        case abt.CaseExpr(abt.Var(v), arms) if v == step_var:
            for arm in arms:
                if arm.label == "Some":
                    return _extract_projected_port(arm.body, arm.binder)
            return None
        case abt.MapExpr(binder, body, abt.Var(v)) if v == step_var:
            return _extract_projected_port(body, binder)
        case _:
            return None


def _unwrap_step_expr(
    expr: abt.Expr,
) -> tuple[abt.Expr, bool, bool, bool, tuple[str, ...]]:
    has_map = False
    has_guard = False
    has_tolerate = False
    after_deps: list[str] = []
    cur = expr
    while True:
        match cur:
            case abt.AfterExpr(deps, body):
                after_deps.extend(deps)
                cur = body
            case abt.MapExpr(_, body, _):
                has_map = True
                cur = body
            case abt.GuardExpr(_, body):
                has_guard = True
                cur = body
            case abt.TolerateExpr(_, body):
                has_tolerate = True
                cur = body
            case _:
                return cur, has_map, has_guard, has_tolerate, tuple(after_deps)


def _producers_of_pred(
    pred: abt.Pred,
    env: Mapping[str, tuple[_Producer, ...]],
    bound: frozenset[str],
) -> list[_Producer]:
    match pred:
        case abt.PLit():
            return []
        case abt.PVar(name):
            if name in bound:
                return []
            return list(env.get(name, ()))
        case abt.PField(abt.PVar(name), fld) if name not in bound:
            return [(qid, port or fld, inf) for qid, port, inf in env.get(name, ())]
        case abt.PField(inner, _) | abt.PIsTag(inner, _) | abt.PNot(inner):
            return _producers_of_pred(inner, env, bound)
        case abt.PIndex(a, b) | abt.PAnd(a, b) | abt.POr(a, b) | abt.PCmp(_, a, b):
            return _producers_of_pred(a, env, bound) + _producers_of_pred(b, env, bound)
        case _:
            return []


def _producers_of_expr(
    expr: abt.Expr,
    env: Mapping[str, tuple[_Producer, ...]],
    sub_outputs: Mapping[str, Mapping[str, tuple[_Producer, ...]]],
    bound: frozenset[str] = frozenset(),
) -> list[_Producer]:
    match expr:
        case abt.Lit():
            return []
        case abt.Var(name):
            if name in bound:
                return []
            return list(env.get(name, ()))
        case abt.FieldExpr(abt.Var(name), fld) if name not in bound:
            if name in sub_outputs:
                return list(sub_outputs[name].get(fld, ()))
            return [(qid, port or fld, inf) for qid, port, inf in env.get(name, ())]
        case (
            abt.FieldExpr(inner, _)
            | abt.WidenExpr(inner, _)
            | abt.BoxExpr(inner)
            | abt.UnboxExpr(inner, _)
            | abt.InjExpr(_, inner, _)
            | abt.TolerateExpr(_, inner)
            | abt.FlattenExpr(inner)
            | abt.GroupByExpr(inner, _)
        ):
            return _producers_of_expr(inner, env, sub_outputs, bound)
        case abt.RecordExpr(fields) | abt.CallExpr(_, fields):
            out: list[_Producer] = []
            for _, fe in fields:
                out.extend(_producers_of_expr(fe, env, sub_outputs, bound))
            return out
        case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
            items_out: list[_Producer] = []
            for it in items:
                items_out.extend(_producers_of_expr(it, env, sub_outputs, bound))
            return items_out
        case abt.CaseExpr(scrut, arms):
            case_out = _producers_of_expr(scrut, env, sub_outputs, bound)
            for arm in arms:
                case_out.extend(_producers_of_expr(arm.body, env, sub_outputs, bound | {arm.binder}))
            return case_out
        case abt.GuardExpr(pred, body):
            return _producers_of_pred(pred, env, bound) + _producers_of_expr(body, env, sub_outputs, bound)
        case abt.ChooseExpr(branches, default):
            ch_out: list[_Producer] = []
            for br in branches:
                ch_out.extend(_producers_of_pred(br.pred, env, bound))
                ch_out.extend(_producers_of_expr(br.body, env, sub_outputs, bound))
            ch_out.extend(_producers_of_expr(default, env, sub_outputs, bound))
            return ch_out
        case abt.AfterExpr(_, body):
            return _producers_of_expr(body, env, sub_outputs, bound)
        case abt.MapExpr(binder, body, over):
            over_prods = _producers_of_expr(over, env, sub_outputs, bound)
            sub_env = dict(env) | {binder: tuple(over_prods)}
            body_prods = _producers_of_expr(body, sub_env, sub_outputs, bound)
            if binder in abt.free_vars_expr(body):
                return body_prods
            return over_prods + body_prods
        case abt.JoinExpr(left, right, _, _):
            return _producers_of_expr(left, env, sub_outputs, bound) + _producers_of_expr(
                right, env, sub_outputs, bound
            )
        case abt.LoopExpr(init, _, binder, until, body):
            init_prods = _producers_of_expr(init, env, sub_outputs, bound)
            return (
                init_prods
                + _producers_of_pred(until, env, bound | {binder})
                + _producers_of_expr(body, env, sub_outputs, bound | {binder})
            )
        case _:
            return []


def _collect_step_edges(
    expr: abt.Expr,
    inferred_ports: frozenset[str],
    env: Mapping[str, tuple[_Producer, ...]],
    sub_outputs: Mapping[str, Mapping[str, tuple[_Producer, ...]]],
    bound: frozenset[str] = frozenset(),
) -> list[_Producer]:
    match expr:
        case abt.AfterExpr(_, body) | abt.TolerateExpr(_, body):
            return _collect_step_edges(body, inferred_ports, env, sub_outputs, bound)
        case abt.GuardExpr(pred, body):
            pred_prods = [(qid, port, False) for qid, port, _ in _producers_of_pred(pred, env, bound)]
            return pred_prods + _collect_step_edges(body, inferred_ports, env, sub_outputs, bound)
        case abt.MapExpr(binder, body, over):
            over_prods = _producers_of_expr(over, env, sub_outputs, bound)
            sub_env = dict(env) | {binder: tuple(over_prods)}
            return _collect_step_edges(body, inferred_ports, sub_env, sub_outputs, bound)
        case abt.CallExpr(_, args):
            out: list[_Producer] = []
            for arg_port, arg_expr in args:
                port_inf = arg_port in inferred_ports
                for qid, src_port, outer_inf in _producers_of_expr(arg_expr, env, sub_outputs, bound):
                    out.append((qid, src_port, outer_inf or port_inf))
            return out
        case _:
            return _producers_of_expr(expr, env, sub_outputs, bound)


def _step_kind_suffix(core: abt.Expr) -> str:
    match core:
        case abt.CallExpr():
            return ""
        case abt.CaseExpr():
            return " [match]"
        case abt.ChooseExpr():
            return " [choose]"
        case abt.FlattenExpr():
            return " [flatten]"
        case abt.ZipExpr():
            return " [zip]"
        case abt.ProductExpr():
            return " [product]"
        case abt.GroupByExpr():
            return " [group_by]"
        case abt.JoinExpr():
            return " [join]"
        case abt.BoxExpr():
            return " [box]"
        case abt.UnboxExpr():
            return " [unbox]"
        case _:
            return ""


def _primary_bindings(wf: abt.Workflow) -> tuple[list[abt.Binding], dict[str, tuple[str, str | None]]]:
    primary_vars: set[str] = set()
    projections: dict[str, tuple[str, str | None]] = {}
    primary: list[abt.Binding] = []
    for b in wf.bindings:
        if isinstance(b.expr, abt.Var) and b.expr.name in primary_vars:
            projections[b.var] = (b.expr.name, None)
            continue
        matched = False
        for cand_sv in primary_vars:
            if (port := _extract_projected_port(b.expr, cand_sv)) is not None:
                projections[b.var] = (cand_sv, port)
                matched = True
                break
        if not matched:
            primary.append(b)
            primary_vars.add(b.var)
    return primary, projections


def _step_names_for_workflow(primary: list[abt.Binding]) -> dict[str, tuple[str, str]]:
    """Return `binding_var -> (local_dot_id, authored_display_name)` for each primary step."""
    stems: list[tuple[str, str, str, int | None]] = []
    counts: dict[str, int] = {}
    for b in primary:
        origin = b.meta.origin
        authored = getattr(origin, "authored_name", None)
        idx = getattr(origin, "index", None)
        if isinstance(authored, str) and isinstance(idx, int):
            stem = Path(authored).stem
            counts[stem] = counts.get(stem, 0) + 1
            stems.append((b.var, stem, authored, idx))
        else:
            sid = b.meta.step_id
            counts[sid] = counts.get(sid, 0) + 1
            stems.append((b.var, sid, sid, None))

    result: dict[str, tuple[str, str]] = {}
    for var, stem, authored, idx in stems:
        local_id = f"{stem}@{idx}" if (idx is not None and counts[stem] > 1) else stem
        result[var] = (local_id, authored)
    return result


def _render_cluster(
    wf: abt.Workflow,
    *,
    cluster_id: str,
    cluster_title: str,
    prefix: str,
    depth: int,
    opts: GraphOptions,
    incoming_env: Mapping[str, tuple[_Producer, ...]],
    root_edges: list[tuple[str, str, dict[str, str]]],
) -> tuple[graphviz.Digraph, dict[str, tuple[_Producer, ...]]]:
    fg = _fg(opts)
    exp_col = _explicit_color(opts)
    cluster = graphviz.Digraph(name=f"cluster_{cluster_id}")
    cluster.attr(label=_dot_label(cluster_title))
    cluster.attr(color="lightblue")

    primary, projections = _primary_bindings(wf)
    names_map = _step_names_for_workflow(primary)

    env: dict[str, tuple[_Producer, ...]] = dict(incoming_env)
    sub_outputs: dict[str, dict[str, tuple[_Producer, ...]]] = {}
    seen_edges: set[tuple[str, str, str | None]] = set()

    primary_by_var = {b.var: b for b in primary}
    all_vars_order = [b.var for b in wf.bindings]

    for var in all_vars_order:
        if var in projections:
            owner_var, proj_port = projections[var]
            if owner_var in sub_outputs and proj_port is not None:
                env[var] = sub_outputs[owner_var].get(proj_port, ())
            else:
                env[var] = tuple((qid, port or proj_port, inf) for qid, port, inf in env.get(owner_var, ()))
            continue

        b = primary_by_var[var]
        local_id, authored_name = names_map[var]
        qual_id = f"{prefix}~{local_id}" if prefix else local_id
        core, has_map, has_guard, has_tolerate, after_deps = _unwrap_step_expr(b.expr)
        inferred_ports = frozenset(getattr(b.meta.origin, "inferred_ports", ()) or ())

        is_pure_subwf = (
            isinstance(core, abt.CallExpr)
            and isinstance(core.target, abt.Workflow)
            and not has_map
            and not has_guard
            and not has_tolerate
        )
        if is_pure_subwf and depth < opts.inline_depth:
            assert isinstance(core, abt.CallExpr) and isinstance(core.target, abt.Workflow)
            sub_wf = core.target
            sub_in: dict[str, tuple[_Producer, ...]] = {}
            for arg_port, arg_expr in core.args:
                port_inf = arg_port in inferred_ports
                prods = [
                    (qid, src_port, outer_inf or port_inf)
                    for qid, src_port, outer_inf in _producers_of_expr(arg_expr, env, sub_outputs)
                ]
                if prods:
                    sub_in[arg_port] = tuple(prods)
            sub_title = (
                b.meta.title
                if b.meta.title is not None
                else (
                    sub_wf.title
                    if sub_wf.title is not None
                    else (local_id if opts.label_stepname else authored_name)
                )
            )
            sub_digraph, sub_out_map = _render_cluster(
                sub_wf,
                cluster_id=qual_id,
                cluster_title=sub_title,
                prefix=qual_id,
                depth=depth + 1,
                opts=opts,
                incoming_env=sub_in,
                root_edges=root_edges,
            )
            cluster.subgraph(sub_digraph)
            sub_outputs[var] = sub_out_map
            flat_sub_prods: list[_Producer] = []
            for p_tuple in sub_out_map.values():
                flat_sub_prods.extend(p_tuple)
            env[var] = tuple(flat_sub_prods)
            continue

        if opts.label_stepname:
            box_label = qual_id
        elif b.meta.title is not None:
            box_label = b.meta.title
        elif isinstance(core, abt.CallExpr) and isinstance(core.target, abt.Workflow) and core.target.title is not None:
            box_label = core.target.title
        else:
            box_label = f"{authored_name}{_step_kind_suffix(core)}"

        styles = ["rounded"]
        if has_map:
            styles.append("bold")
        if has_guard or has_tolerate:
            styles.append("dashed")
        node_attrs: dict[str, str] = {
            "label": _dot_label(box_label),
            "shape": "box",
            "style": ", ".join(styles),
            "color": fg,
            "fontcolor": fg,
        }
        if isinstance(core, abt.CallExpr) and isinstance(core.target, abt.Workflow):
            node_attrs["peripheries"] = "2"
        cluster.node(qual_id, **node_attrs)
        env[var] = ((qual_id, None, False),)

        for src_id, src_port, is_inf in _collect_step_edges(b.expr, inferred_ports, env, sub_outputs):
            if src_id == qual_id:
                continue
            dedup_key = (src_id, qual_id, src_port if opts.label_edges else None)
            if dedup_key in seen_edges:
                continue
            seen_edges.add(dedup_key)
            edge_attrs: dict[str, str] = {"color": fg if is_inf else exp_col}
            if opts.label_edges:
                if src_port:
                    edge_attrs["label"] = src_port
                edge_attrs["fontcolor"] = fg
            root_edges.append((src_id, qual_id, edge_attrs))

        for dep_var in after_deps:
            for dep_id, _, _ in env.get(dep_var, ()):
                dedup_after = (dep_id, qual_id, "__after__" if opts.label_edges else None)
                if dep_id != qual_id and dedup_after not in seen_edges:
                    seen_edges.add(dedup_after)
                    root_edges.append((dep_id, qual_id, {"color": exp_col, "style": "dashed"}))

    wf_out_producers: dict[str, tuple[_Producer, ...]] = {}
    for out_name, out_expr in wf.outputs:
        wf_out_producers[out_name] = tuple(_producers_of_expr(out_expr, env, sub_outputs))
    return cluster, wf_out_producers


def draw_workflow(
    workflow: abt.Workflow,
    *,
    options: GraphOptions | None = None,
    name: str | None = None,
) -> graphviz.Digraph:
    """Render a Kernel `abt.Workflow` into a Graphviz `Digraph`.

    Args:
        workflow: Statically checked Kernel workflow to visualize.
        options: Visual styling and subworkflow expansion options (`GraphOptions`).
        name: Optional override for the root Graphviz graph name.

    Returns:
        A `graphviz.Digraph` ready for Jupyter display, `.render()`, or `.pipe()`.
    """
    opts = options or GraphOptions()
    root_name = name or workflow.name
    fg = _fg(opts)
    root = graphviz.Digraph(name=root_name)
    root.attr(newrank="True")
    root.attr(compound="true")
    root.attr(bgcolor=opts.background or "transparent")
    root.attr(fontcolor=fg)
    root_edges: list[tuple[str, str, dict[str, str]]] = []
    top_title = workflow.title if workflow.title is not None else root_name
    top_cluster, _ = _render_cluster(
        workflow,
        cluster_id=root_name,
        cluster_title=top_title,
        prefix="",
        depth=0,
        opts=opts,
        incoming_env={},
        root_edges=root_edges,
    )
    for src_id, dst_id, attrs in root_edges:
        top_cluster.edge(src_id, dst_id, **attrs)
    root.subgraph(top_cluster)
    return root
