"""Lift verified Kernel `abt.Task` and `abt.Workflow` nodes into canonical 0.2.0 `.wic` documents."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from . import schema, syntax
from .elaborate import elaborate_workflow
from .schema import (
    ChooseArmDict,
    MapDict,
    NeedsDict,
    StageDict,
    StepDict,
    ToolDict,
    ToolWicDoc,
    WicDoc,
    WorkflowDict,
    WorkflowWicDoc,
)

__all__ = [
    "format_capture",
    "format_needs",
    "format_port_decl",
    "format_pred",
    "format_template",
    "format_words",
    "to_wic_doc",
    "val_to_yaml",
]


def _format_type_local(typ: types.Type) -> str:
    from .wic import format_type

    return format_type(typ)


def val_to_yaml(val: abt.Val, typ: types.Type | None = None) -> Any:
    """Convert a canonical Kernel `abt.Val` into a plain YAML 1.2 Python value."""
    match val:
        case abt.BoolVal(b):
            return b
        case abt.IntVal(i):
            return i
        case abt.FloatVal(f):
            return f
        case abt.StringVal(s):
            return s
        case abt.FileVal(loc=p):
            return p
        case abt.DirVal(loc=p):
            return p
        case abt.ListVal(items):
            elem_t = typ.elem if isinstance(typ, types.ListT) else None
            return [val_to_yaml(it, elem_t) for it in items]
        case abt.MapVal(items):
            vt = typ.value if isinstance(typ, types.MapT) else None
            return {k: val_to_yaml(v, vt) for k, v in items}
        case abt.RecordVal(items):
            if not items and (typ is None or typ == types.UNIT):
                return None
            fmap = typ.fields if isinstance(typ, types.RecordT) else {}
            return {k: val_to_yaml(v, fmap.get(k)) for k, v in items}
        case abt.InjVal(lbl, payload):
            if isinstance(typ, types.SumT):
                if types.is_opt(typ):
                    return None if lbl == "Null" else val_to_yaml(payload, typ.arms["Some"])
                if types.is_enum(typ):
                    return lbl
                if syntax.is_union_sum(typ):
                    return val_to_yaml(payload, typ.arms.get(lbl))
            if payload == abt.UNIT_VAL:
                return lbl
            return {lbl: val_to_yaml(payload)}
        case abt.DynVal(inner):
            return val_to_yaml(inner)


def _fmt_port_ref(ref: abt.PortRef) -> str:
    return f"{{{ref.port}.{ref.field}}}" if ref.field is not None else f"{{{ref.port}}}"


def format_template(tmpl: abt.Template) -> str:
    """Render a Kernel `abt.Template` back into a 0.2.0 `str_tpl` string."""
    out: list[str] = []
    for seg in tmpl:
        if isinstance(seg, str):
            out.append(seg.replace("{", "{{").replace("}", "}}"))
        else:
            out.append(_fmt_port_ref(seg))
    return "".join(out)


def _fmt_word(word: abt.Word) -> str:
    match word:
        case abt.LitWord(text):
            if "{" in text or "}" in text:
                return syntax.format_quoted(text)
            return syntax.format_cmd_lit(text)
        case abt.HoleWord(ref):
            return _fmt_port_ref(ref)
        case abt.JoinWord(parts):
            chunks: list[str] = []
            for part in parts:
                if isinstance(part, abt.LitWord):
                    if any(ch.isspace() or ch in '"' for ch in part.text):
                        chunks.append(syntax.format_quoted(part.text))
                    else:
                        chunks.append(part.text.replace("{", "{{").replace("}", "}}"))
                elif isinstance(part, abt.HoleWord):
                    chunks.append(_fmt_port_ref(part.ref))
                else:
                    chunks.append(_fmt_word(part))
            return "".join(chunks)
        case abt.FlagWord(src, words):
            ref_s = f"{src.port}.{src.field}" if src.field else src.port
            return f"{{{ref_s}: {format_words(words)}}}"
        case abt.OptWord(src, binder, words) | abt.RepeatWord(src, binder, words):
            ref_s = f"{src.port}.{src.field}" if src.field else src.port
            return f"{{{ref_s} as {binder}: {format_words(words)}}}"


def format_words(words: Sequence[abt.Word]) -> str:
    """Render a sequence of Kernel `abt.Word`s into a canonical 0.2.0 `cmd_tpl` string."""
    return " ".join(_fmt_word(w) for w in words)


def _fmt_pred_lit(val: abt.Val) -> str:
    match val:
        case abt.BoolVal(b):
            return "true" if b else "false"
        case abt.IntVal(i):
            return str(i)
        case abt.FloatVal(f):
            return repr(f)
        case abt.StringVal(s):
            return syntax.format_quoted(s)
        case abt.InjVal(lbl, abt.RecordVal(())):
            return "null" if lbl == "Null" else f".{lbl}"
        case _:
            return syntax.format_quoted(str(val))


def format_pred(pred: abt.Pred) -> str:
    """Render a Kernel `abt.Pred` into canonical 0.2.0 predicate syntax."""
    match pred:
        case abt.PLit(val):
            return _fmt_pred_lit(val)
        case abt.PVar(name):
            return name
        case abt.PField(target, field):
            return f"{format_pred(target)}.{field}"
        case abt.PIndex(target, index):
            return f"{format_pred(target)}[{format_pred(index)}]"
        case abt.PIsTag(target, label):
            if label == "Null":
                return f"({format_pred(target)} == null)"
            return f"({format_pred(target)} == .{label})"
        case abt.PNot(abt.PIsTag(target, "Null")):
            return f"({format_pred(target)} != null)"
        case abt.PNot(inner):
            return f"(not {format_pred(inner)})"
        case abt.PAnd(left, right):
            return f"({format_pred(left)} and {format_pred(right)})"
        case abt.POr(left, right):
            return f"({format_pred(left)} or {format_pred(right)})"
        case abt.PCmp(op, left, right):
            return f"({format_pred(left)} {op} {format_pred(right)})"


def format_port_decl(port: abt.PortDecl) -> str:
    """Format a Kernel `PortDecl` into a canonical `port_decl` string."""
    tstr = _format_type_local(port.typ)
    if port.default is None:
        return tstr
    raw_py = val_to_yaml(port.default, port.typ)
    if isinstance(raw_py, bool):
        dstr = "true" if raw_py else "false"
    elif raw_py is None:
        dstr = "null"
    elif isinstance(raw_py, (int, float)):
        dstr = str(raw_py)
    elif isinstance(raw_py, str):
        if isinstance(port.typ, types.SumT) and types.is_enum(port.typ):
            dstr = raw_py
        else:
            dstr = syntax.format_quoted(raw_py)
    else:
        import json

        dstr = json.dumps(raw_py)
    return f"{tstr} = {dstr}"


def format_capture(typ: types.Type, cap: abt.Capture) -> str:
    """Format an output `(typ, capture)` pair into canonical 0.2.0 `out_decl` syntax."""
    tstr = _format_type_local(typ)
    match cap:
        case abt.StdoutCapture():
            return f"{tstr} = stdout"
        case abt.StderrCapture():
            return f"{tstr} = stderr"
        case abt.GlobCapture(tmpl):
            return f"{tstr} = glob({syntax.format_quoted(format_template(tmpl))})"
        case abt.PathCapture(tmpl):
            return f"{tstr} = path({syntax.format_quoted(format_template(tmpl))})"
        case abt.TextOfCapture(abt.StdoutCapture()):
            return f"{tstr} = text(stdout)"
        case abt.TextOfCapture(abt.StderrCapture()):
            return f"{tstr} = text(stderr)"
        case abt.TextOfCapture() as tc:
            assert isinstance(tc.source, tuple)
            return f"{tstr} = text({syntax.format_quoted(format_template(tc.source))})"


def _fmt_bytes(num_bytes: int) -> str:
    for unit, mult in (("TiB", 2**40), ("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10)):
        if num_bytes % mult == 0:
            return f"{num_bytes // mult} {unit}"
    return f"{num_bytes} B"


def _fmt_seconds(sec: int) -> str:
    for unit, mult in (("d", 86400), ("h", 3600), ("m", 60)):
        if sec % mult == 0:
            return f"{sec // mult} {unit}"
    return f"{sec} s"


def format_needs(needs: abt.Needs) -> tuple[NeedsDict, dict[str, str]]:
    """Split a Kernel `Needs` into `(NeedsDict, env_dict)`."""
    nd: NeedsDict = {}
    if needs.cores is not None:
        nd["cores"] = needs.cores
    if needs.memory_bytes is not None:
        nd["memory"] = _fmt_bytes(needs.memory_bytes)
    if needs.disk_bytes is not None:
        nd["disk"] = _fmt_bytes(needs.disk_bytes)
    if needs.gpus is not None:
        nd["gpus"] = needs.gpus
    if needs.time_seconds is not None:
        nd["time"] = _fmt_seconds(needs.time_seconds)
    if needs.network is not None:
        nd["network"] = needs.network
    if needs.gpu_runtime is not None:
        nd["gpu_runtime"] = needs.gpu_runtime
    if needs.gpu_capability is not None:
        nd["gpu_capability"] = needs.gpu_capability
    env_d = {k: format_template(v) for k, v in needs.env}
    return nd, env_d


def _format_stages(stages: Sequence[abt.Stage]) -> list[StageDict]:
    out: list[StageDict] = []
    for st in stages:
        if isinstance(st, abt.StageInput):
            item: schema.StageInputDict = {"input": st.port, "as": format_template(st.as_name)}
            if st.writable:
                item["writable"] = True
            out.append(item)
        else:
            out.append({"text": format_template(st.content), "as": format_template(st.name)})
    return out


def _scaffold_capture(typ: types.Type, name: str) -> abt.Capture:
    base = typ.arms["Some"] if isinstance(typ, types.SumT) and types.is_opt(typ) else typ
    if isinstance(base, types.ListT):
        base = base.elem
    if isinstance(base, (types.FileT, types.DirT)):
        return abt.GlobCapture((f"{name}*",))
    return abt.TextOfCapture(abt.StdoutCapture())


def _lift_task(
    task: abt.Task, *, scaffold: bool
) -> tuple[ToolWicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    if isinstance(task, abt.CodeTask):
        return None, (
            syntax.diag_err(
                diagnostics.Code.E302,
                f"Reserved CodeTask {task.name!r} has no 0.2.0 `.wic` representation",
                "Wait for 0.9.0 CodeTask support or author a `tool:` command/script.",
            ),
        )
    if isinstance(task, abt.OpaqueTask):
        if not scaffold:
            return None, (
                syntax.diag_err(
                    diagnostics.Code.E301,
                    f"Opaque {task.dialect!r} task {task.name!r} cannot be lifted losslessly to 0.2.0 `.wic`",
                    "Pass `--scaffold` (or `scaffold=True`) to emit an editable 0.2.0 tool stub.",
                ),
            )
        data: ToolDict = {"tool": task.name}
        if task.container is not None:
            data["container"] = task.container
        nd, env_d = format_needs(task.needs)
        if nd:
            data["needs"] = nd
        if env_d:
            data["env"] = env_d
        if task.labels:
            data["labels"] = sorted(task.labels)
        if task.inputs:
            data["inputs"] = {p.name: format_port_decl(p) for p in task.inputs}
        if task.outputs:
            data["outputs"] = {
                o.name: format_capture(o.typ, _scaffold_capture(o.typ, o.name)) for o in task.outputs
            }
        data["script"] = f"# TODO: port opaque {task.dialect} task {task.name}\nexit 1\n"
        return ToolWicDoc(data), ()

    data = {"tool": task.name}
    container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
    if container is not None:
        data["container"] = container
    nd, env_d = format_needs(task.needs)
    if nd:
        data["needs"] = nd
    if env_d:
        data["env"] = env_d
    if task.labels:
        data["labels"] = sorted(task.labels)
    if task.inputs:
        data["inputs"] = {p.name: format_port_decl(p) for p in task.inputs}
    if task.outputs:
        data["outputs"] = {
            o.name: format_capture(o.typ, o.capture if o.capture is not None else _scaffold_capture(o.typ, o.name))
            for o in task.outputs
        }
    if task.stage:
        data["stage"] = _format_stages(task.stage)
    if isinstance(task, abt.ExecTask):
        if task.stdin is not None:
            data["stdin"] = f"{task.stdin.port}.{task.stdin.field}" if task.stdin.field else task.stdin.port
        if task.stdout is not None:
            data["stdout"] = format_template(task.stdout)
        if task.stderr is not None:
            data["stderr"] = format_template(task.stderr)
        if isinstance(task.cmd, abt.Entrypoint):
            data["entrypoint"] = format_words(task.cmd.args)
        else:
            data["command"] = format_words((task.cmd.program, *task.cmd.args))
    else:
        if task.interp == ("bash", "-euo", "pipefail"):
            data["script"] = task.body
        else:
            data["script"] = {"interp": list(task.interp), "body": task.body}
    return ToolWicDoc(data), ()


class _CannotWrite(Exception):
    """An expression with no 0.2.0 `.wic` form; the lift reports it as an error on its step."""


@dataclass(frozen=True, slots=True)
class _Inline:
    """The written value of a variable bound to a plain value, placed wherever the variable is read."""

    value: Any


# How a kernel variable is written: under another name, or as the plain value it was bound to.
type _Names = Mapping[str, str | _Inline]

_PLAIN_VALUES = (abt.Var, abt.FieldExpr, abt.Lit, abt.ListExpr, abt.RecordExpr, abt.InjExpr, abt.WidenExpr)


def _written_name(name: str, var_aliases: _Names) -> Any:
    written = var_aliases.get(name, name)
    return written.value if isinstance(written, _Inline) else syntax.tagged("!*", written)


def _expr_to_val_ref(expr: abt.Expr, var_aliases: _Names) -> Any:
    """Write a value expression; `None` is the value null, and `_CannotWrite` is raised for anything else."""
    match expr:
        case abt.Var(name):
            return _written_name(name, var_aliases)
        case abt.FieldExpr(target, fld):
            base = _expr_to_val_ref(target, var_aliases)
            if isinstance(base, TaggedScalar):
                return _written_name(f"{base.value}.{fld}", var_aliases)
            if isinstance(base, dict) and fld in base:
                return base[fld]
            raise _CannotWrite(expr)
        case abt.Lit(val, of):
            return val_to_yaml(val, of)
        case abt.ListExpr(items):
            return [_expr_to_val_ref(it, var_aliases) for it in items]
        case abt.RecordExpr(fields):
            return {k: _expr_to_val_ref(v, var_aliases) for k, v in fields}
        case abt.InjExpr(lbl, payload, as_t):
            if types.is_opt(as_t):
                return None if lbl == "Null" else _expr_to_val_ref(payload, var_aliases)
            if types.is_enum(as_t):
                return lbl
            return _expr_to_val_ref(payload, var_aliases)
        case abt.WidenExpr(inner) | abt.BoxExpr(inner):
            return _expr_to_val_ref(inner, var_aliases)
        case _:
            raise _CannotWrite(expr)


def _extract_projected_port(expr: abt.Expr, step_var: str) -> str | None:
    match expr:
        case abt.FieldExpr(abt.Var(v), port) if v == step_var:
            return port
        case abt.MapExpr(b, body, abt.Var(v)) if v == step_var:
            return _extract_projected_port(body, b)
        case abt.CaseExpr(abt.Var(v), arms) if v == step_var:
            for arm in arms:
                if arm.label == "Some" and isinstance(arm.body, abt.InjExpr):
                    return _extract_projected_port(arm.body.payload, arm.binder)
            return None
        case _:
            return None


def _is_drop_nulls_over(expr: abt.Expr) -> abt.Expr | None:
    if not isinstance(expr, abt.FlattenExpr) or not isinstance(expr.expr, abt.MapExpr):
        return None
    mp = expr.expr
    if not isinstance(mp.body, abt.CaseExpr) or mp.body.scrutinee != abt.Var(mp.binder):
        return None
    labels = {a.label for a in mp.body.arms}
    return mp.over if labels == {"Some", "Null"} else None


def _lift_step_expr(
    expr: abt.Expr,
    var_aliases: _Names,
    var_to_step: Mapping[str, str],
    foreign: dict[str, abt.Task | abt.Workflow],
    diags: list[diagnostics.Diagnostic],
    *,
    scaffold: bool,
) -> StepDict:
    """Write one step; a callee is written in place in `run:`, and a foreign file stays a path, kept in `foreign`."""
    step: StepDict = {}
    cur = expr
    if isinstance(cur, abt.AfterExpr):
        step["after"] = [var_to_step.get(d, d) for d in cur.deps]
        cur = cur.body

    maps: list[MapDict] = []
    local_aliases = dict(var_aliases)
    while isinstance(cur, abt.MapExpr):
        if (dn_src := _is_drop_nulls_over(cur.over)) is not None:
            maps.append({"over": _expr_to_val_ref(dn_src, local_aliases),
                        "as": syntax.tagged("!&", cur.binder), "drop_nulls": True})
        elif isinstance(cur.over, abt.ZipExpr) and len(cur.over.lists) > 1:
            binders = [f"{cur.binder}_{i}" for i in range(len(cur.over.lists))]
            for i, bname in enumerate(binders):
                local_aliases[f"{cur.binder}._{i}"] = bname
            maps.append({
                "over": [_expr_to_val_ref(le, local_aliases) for le in cur.over.lists],
                "as": [syntax.tagged("!&", b) for b in binders],
            })
        else:
            maps.append({"over": _expr_to_val_ref(cur.over, local_aliases), "as": syntax.tagged("!&", cur.binder)})
        cur = cur.body
    if maps:
        step["map"] = maps[0] if len(maps) == 1 else maps

    if isinstance(cur, abt.CaseExpr) and isinstance(cur.scrutinee, abt.GuardExpr):
        step["when"] = format_pred(cur.scrutinee.pred)
        some_arm = next((a for a in cur.arms if a.label == "Some"), None)
        if some_arm is not None:
            cur = some_arm.body
    if isinstance(cur, abt.GuardExpr):
        step["when"] = format_pred(cur.pred)
        cur = cur.body
    if isinstance(cur, abt.TolerateExpr):
        step["on_failure"] = "tolerate" if cur.codes == frozenset({1}) else {"tolerate": sorted(cur.codes)}
        cur = cur.body

    match cur:
        case abt.CallExpr(target, args):
            callee: WorkflowWicDoc | ToolWicDoc | None = None
            if isinstance(target, abt.OpaqueTask) and isinstance(target.payload, Mapping) and "path" in target.payload and not scaffold:
                foreign_path = str(target.payload["path"])
                step["run"] = foreign_path
                foreign[foreign_path] = target
            elif isinstance(target, abt.Workflow):
                callee, callee_diags = _lift_workflow(target, foreign, scaffold=scaffold)
                diags.extend(callee_diags)
            else:
                callee, callee_diags = _lift_task(target, scaffold=scaffold)
                diags.extend(callee_diags)
            if callee is not None:
                step["run"] = callee.data
            in_d = {pname: _expr_to_val_ref(aexpr, local_aliases) for pname, aexpr in args}
            if in_d:
                step["in"] = in_d
        case abt.CaseExpr(scrut, arms):
            cases: dict[str, Any] = {}
            for arm in arms:
                arm_val = _lift_arm_body(arm.body, local_aliases, var_to_step, foreign, diags, scaffold=scaffold)
                if arm.binder != "_":
                    tag = syntax.tagged("!&", arm.binder)
                    cases[arm.label] = ({"as": tag} | arm_val) if isinstance(arm_val, dict) and any(
                        k in arm_val for k in ("run", "match", "choose", "flatten", "zip", "product", "group_by", "join", "box", "unbox")
                    ) else {"as": tag, "then": arm_val}
                else:
                    cases[arm.label] = arm_val
            step["match"] = {"on": _expr_to_val_ref(scrut, local_aliases), "cases": cases}
        case abt.ChooseExpr(branches, default):
            choose_arms: list[ChooseArmDict] = []
            for br in branches:
                bval = _lift_arm_body(br.body, local_aliases, var_to_step, foreign, diags, scaffold=scaffold)
                if isinstance(bval, dict) and any(
                    k in bval for k in ("run", "match", "choose", "flatten", "zip", "product", "group_by", "join", "box", "unbox")
                ):
                    choose_arms.append(cast(ChooseArmDict, {"when": format_pred(br.pred), **bval}))
                else:
                    choose_arms.append({"when": format_pred(br.pred), "then": bval})
            choose_arms.append({"else": _lift_arm_body(default, local_aliases,
                               var_to_step, foreign, diags, scaffold=scaffold)})
            step["choose"] = choose_arms
        case abt.FlattenExpr(inner):
            step["flatten"] = _expr_to_val_ref(inner, local_aliases)
        case abt.ZipExpr(lists):
            step["zip"] = [_expr_to_val_ref(le, local_aliases) for le in lists]
        case abt.ProductExpr(lists):
            step["product"] = [_expr_to_val_ref(le, local_aliases) for le in lists]
        case abt.GroupByExpr(inner, key):
            step["group_by"] = {"over": _expr_to_val_ref(inner, local_aliases), "key": key}
        case abt.JoinExpr(left, right, lk, rk):
            on_val: str | list[str] = lk if lk == rk else [lk, rk]
            step["join"] = {
                "left": _expr_to_val_ref(left, local_aliases),
                "right": _expr_to_val_ref(right, local_aliases),
                "on": on_val,
            }
        case abt.BoxExpr(inner):
            step["box"] = _expr_to_val_ref(inner, local_aliases)
        case abt.UnboxExpr(inner, to_type):
            step["unbox"] = {"value": _expr_to_val_ref(inner, local_aliases), "as": _format_type_local(to_type)}
        case _:
            raise _CannotWrite(cur)
    return step


def _lift_arm_body(
    body: abt.Expr,
    var_aliases: _Names,
    var_to_step: Mapping[str, str],
    foreign: dict[str, abt.Task | abt.Workflow],
    diags: list[diagnostics.Diagnostic],
    *,
    scaffold: bool,
) -> Any:
    """Write an arm: a plain value as it is, anything else as a step."""
    if isinstance(body, _PLAIN_VALUES):
        return _expr_to_val_ref(body, var_aliases)
    return _lift_step_expr(body, var_aliases, var_to_step, foreign, diags, scaffold=scaffold)


def _no_wic_form(step_id: str) -> diagnostics.Diagnostic:
    return syntax.diag_err(
        diagnostics.Code.E301,
        f"Step {step_id!r} has no 0.2.0 `.wic` form",
        "Write it as a `run:`, `match:`, `choose:` or relational step over named values.",
    )


def _lift_workflow(
    wf: abt.Workflow, foreign: dict[str, abt.Task | abt.Workflow], *, scaffold: bool
) -> tuple[WorkflowWicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    """Write `wf` as one document with every callee in place; `foreign` collects the files it names by path."""
    diags: list[diagnostics.Diagnostic] = []
    data: WorkflowDict = {"workflow": wf.name}
    if wf.title is not None:
        data["title"] = wf.title
    if wf.inputs:
        data["inputs"] = {p.name: format_port_decl(p) for p in wf.inputs}

    step_vars = {b.var: idx for idx, b in enumerate(wf.bindings)}
    projected_of: dict[str, dict[str, str]] = {}
    direct_out_of: dict[str, str] = {}
    skip_vars: set[str] = set()

    for b in wf.bindings:
        if isinstance(b.expr, abt.Var) and b.expr.name in step_vars and b.expr.name.startswith("_step_"):
            direct_out_of[b.expr.name] = b.var
            skip_vars.add(b.var)
            continue
        for cand_sv in step_vars:
            if (port := _extract_projected_port(b.expr, cand_sv)) is not None:
                projected_of.setdefault(cand_sv, {})[port] = b.var
                skip_vars.add(b.var)
                break

    steps_map: dict[str, StepDict] = {}
    var_to_step: dict[str, str] = {}
    var_aliases: dict[str, str | _Inline] = {}
    used_step_names: set[str] = set()

    for b in wf.bindings:
        if b.var in skip_vars:
            continue
        if isinstance(b.expr, _PLAIN_VALUES):
            # `.wic` has no step that only names a value, so the value is written wherever the name is read.
            try:
                var_aliases[b.var] = _Inline(_expr_to_val_ref(b.expr, var_aliases))
            except _CannotWrite:
                diags.append(_no_wic_form(b.meta.step_id))
            continue
        raw_sname = b.meta.step_id
        sname = raw_sname
        idx = 2
        while sname in used_step_names:
            sname = f"{raw_sname}_{idx}"
            idx += 1
        used_step_names.add(sname)

        try:
            sdict = _lift_step_expr(b.expr, var_aliases, var_to_step, foreign, diags, scaffold=scaffold)
        except _CannotWrite:
            diags.append(_no_wic_form(raw_sname))
            continue
        var_to_step[b.var] = sname
        if b.meta.title is not None:
            sdict["title"] = b.meta.title
        if b.meta.labels:
            sdict["labels"] = sorted(b.meta.labels)

        proj = projected_of.get(b.var, {})
        for out_name, out_expr in wf.outputs:
            if (port := _extract_projected_port(out_expr, b.var)) is not None and port not in proj:
                bname = f"{sname}_{port}"
                proj[port] = bname
        if proj:
            sdict["out"] = {p: syntax.tagged("!&", bname) for p, bname in proj.items()}
        elif b.var in direct_out_of:
            sdict["out"] = syntax.tagged("!&", direct_out_of[b.var])
        elif any(oe == abt.Var(b.var) for _, oe in wf.outputs) or not b.var.startswith("_step_"):
            bname = b.var if not b.var.startswith("_") else f"{sname}_out"
            var_aliases[b.var] = bname
            sdict["out"] = syntax.tagged("!&", bname)
        steps_map[sname] = sdict

    if steps_map:
        data["steps"] = steps_map

    out_d: dict[str, Any] = {}
    for oname, oexpr in wf.outputs:
        assigned = False
        for sv, proj_map in projected_of.items():
            if (port := _extract_projected_port(oexpr, sv)) is not None and port in proj_map:
                out_d[oname] = syntax.tagged("!*", proj_map[port])
                assigned = True
                break
        if not assigned:
            for sv, sname in var_to_step.items():
                s_outs = steps_map[sname].get("out")
                if isinstance(s_outs, dict) and (port := _extract_projected_port(oexpr, sv)) is not None and port in s_outs:
                    out_d[oname] = syntax.tagged("!*", str(s_outs[port].value))
                    assigned = True
                    break
        if not assigned:
            try:
                out_d[oname] = _expr_to_val_ref(oexpr, var_aliases)
            except _CannotWrite:
                diags.append(_no_wic_form(f"outputs.{oname}"))
    if out_d:
        data["outputs"] = out_d

    if any(d.severity is diagnostics.Severity.ERROR for d in diags):
        return None, tuple(diags)
    return WorkflowWicDoc(data), tuple(diags)


def _reload_mismatch(
    doc: WorkflowWicDoc, wf: abt.Workflow, foreign: Mapping[str, abt.Task | abt.Workflow]
) -> tuple[diagnostics.Diagnostic, ...]:
    """Errors when the written document does not load back with the inputs and output types of `wf`."""
    reloaded, load_diags = elaborate_workflow(doc, syntax.DictResolver(foreign))
    same_ports = reloaded is not None and (
        [(port.name, port.typ) for port in reloaded.inputs] == [(port.name, port.typ) for port in wf.inputs]
        and statics.check_workflow(reloaded).output_types == statics.check_workflow(wf).output_types
    )
    if same_ports and not load_diags:
        return ()
    cause = load_diags[0].message if load_diags else "the inputs or the output types differ"
    return (
        syntax.diag_err(
            diagnostics.Code.E301,
            f"Workflow {wf.name!r} has no 0.2.0 `.wic` form that loads back as it is ({cause})",
            "Write it as `run:`, `match:`, `choose:` or relational steps over named values.",
        ),
    )


def to_wic_doc(
    obj: abt.Task | abt.Workflow, *, scaffold: bool = False
) -> tuple[WicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    """Lift a verified Kernel `abt.Task` or `abt.Workflow` into one 0.2.0 `WicDoc` that loads back as it is."""
    if not isinstance(obj, abt.Workflow):
        return _lift_task(obj, scaffold=scaffold)
    foreign: dict[str, abt.Task | abt.Workflow] = {}
    doc, lift_diags = _lift_workflow(obj, foreign, scaffold=scaffold)
    if doc is None:
        return None, lift_diags
    mismatch = _reload_mismatch(doc, obj, foreign)
    return (None, mismatch) if mismatch else (doc, lift_diags)
