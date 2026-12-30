"""Lift verified Kernel `abt.Task` and `abt.Workflow` nodes into canonical 0.2.0 `.wic` documents."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, assert_never
from ruamel.yaml.comments import TaggedScalar

from sophios import conventions, diagnostics
from sophios.kernel import abt, statics, types
from . import schema, syntax
from .elaborate import check_yaml_literal, elaborate_workflow
from .schema import (
    ChooseArmDict,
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
                    return union_yaml(lbl, val_to_yaml(payload, typ.arms[lbl]), typ)
            if payload == abt.UNIT_VAL:
                return lbl
            return {lbl: val_to_yaml(payload)}
        case abt.DynVal(inner):
            return val_to_yaml(inner)


def union_yaml(label: str, bare: Any, union: types.SumT) -> Any:
    """Arm `label`'s value `bare`, written bare when the reader takes it back as `label`, else as `{label: bare}`."""
    lit, _ = check_yaml_literal(bare, union)
    if isinstance(lit, abt.Lit) and isinstance(lit.value, abt.InjVal) and lit.value.label == label:
        return bare
    return {label: bare}


class _CannotWrite(Exception):
    """An expression with no 0.2.0 `.wic` form; the lift reports it as an error on its step or tool."""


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


# The clauses a word sits in, outermost first: each clause's kernel binder and the head it is written under.
type _Clauses = tuple[tuple[str, abt.PortRef], ...]


def _read_back(written: abt.PortRef, clauses: _Clauses) -> abt.PortRef:
    """What the reader takes `written` to mean: inside a clause, its head's own name is the item."""
    for binder, head in reversed(clauses):
        if head.field is None and written.port == head.port:
            return abt.PortRef(binder, written.field)
        if head.field is not None and written == head:
            return abt.PortRef(binder)
    return written


def _written_ref(ref: abt.PortRef, clauses: _Clauses) -> abt.PortRef:
    """`ref` written under the heads of the clauses around it; a name a nearer clause hides cannot be written."""
    written = ref
    for binder, head in clauses:
        if ref.port != binder:
            continue
        if head.field is None:
            written = abt.PortRef(head.port, ref.field)
        elif ref.field is None:
            written = head
        else:
            raise _CannotWrite(ref)
    if _read_back(written, clauses) != ref:
        raise _CannotWrite(ref)
    return written


def _fmt_word(word: abt.Word, clauses: _Clauses) -> str:
    match word:
        case abt.LitWord(text):
            if "{" in text or "}" in text:
                return syntax.format_quoted(text)
            return syntax.format_cmd_lit(text)
        case abt.HoleWord(ref):
            return _fmt_port_ref(_written_ref(ref, clauses))
        case abt.JoinWord(parts):
            chunks: list[str] = []
            for part in parts:
                if isinstance(part, abt.LitWord):
                    if any(ch.isspace() or ch in '"' for ch in part.text):
                        chunks.append(syntax.format_quoted(part.text))
                    else:
                        chunks.append(part.text.replace("{", "{{").replace("}", "}}"))
                else:
                    chunks.append(_fmt_port_ref(_written_ref(part.ref, clauses)))
            return "".join(chunks)
        case abt.FlagWord(src, words):
            head = _written_ref(src, clauses)
            return f"{_fmt_port_ref(head)[:-1]}: {_fmt_words(words, clauses)}}}"
        case abt.OptWord(src, binder, words) | abt.RepeatWord(src, binder, words):
            head = _written_ref(src, clauses)
            return f"{_fmt_port_ref(head)[:-1]}: {_fmt_words(words, (*clauses, (binder, head)))}}}"


def _fmt_words(words: Sequence[abt.Word], clauses: _Clauses) -> str:
    return " ".join(_fmt_word(w, clauses) for w in words)


def format_words(words: Sequence[abt.Word]) -> str:
    """Render Kernel `abt.Word`s as a 0.2.0 `cmd_tpl` string; raises `_CannotWrite` for a hidden name."""
    return _fmt_words(words, ())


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


def _fmt_pred(pred: abt.Pred, names: "_Names") -> str:
    """`pred` with each variable under its written name; a variable written as a plain value cannot be."""
    match pred:
        case abt.PLit(val):
            return _fmt_pred_lit(val)
        case abt.PVar(name):
            written = names.get(name, name)
            if isinstance(written, _Inline):
                raise _CannotWrite(pred)
            return written
        case abt.PField(abt.PVar(name), field) if isinstance((alias := names.get(f"{name}.{field}")), str):
            return alias
        case abt.PField(target, field):
            return f"{_fmt_pred(target, names)}.{field}"
        case abt.PIndex(target, index):
            return f"{_fmt_pred(target, names)}[{_fmt_pred(index, names)}]"
        case abt.PLen(target):
            return f"len({_fmt_pred(target, names)})"
        case abt.PHas(target, key):
            return f"has({_fmt_pred(target, names)}, {_fmt_pred(key, names)})"
        case abt.PIsTag(target, label):
            if label == "Null":
                return f"({_fmt_pred(target, names)} == null)"
            return f"({_fmt_pred(target, names)} == .{label})"
        case abt.PNot(abt.PIsTag(target, "Null")):
            return f"({_fmt_pred(target, names)} != null)"
        case abt.PNot(inner):
            return f"(not {_fmt_pred(inner, names)})"
        case abt.PAnd(left, right):
            return f"({_fmt_pred(left, names)} and {_fmt_pred(right, names)})"
        case abt.POr(left, right):
            return f"({_fmt_pred(left, names)} or {_fmt_pred(right, names)})"
        case abt.PCmp(op, left, right):
            return f"({_fmt_pred(left, names)} {op} {_fmt_pred(right, names)})"


def format_pred(pred: abt.Pred) -> str:
    """Render a Kernel `abt.Pred` into canonical 0.2.0 predicate syntax."""
    return _fmt_pred(pred, {})


def format_port_decl(port: abt.PortDecl) -> str:
    """Format a Kernel `PortDecl` into a canonical `port_decl` string."""
    tstr = _format_type_local(port.typ)
    if port.default is None:
        return tstr
    raw_py = val_to_yaml(port.default, port.typ)
    match raw_py:
        case bool():
            dstr = "true" if raw_py else "false"
        case None:
            dstr = "null"
        case int() | float():
            dstr = str(raw_py)
        case str():
            dstr = raw_py if types.is_enum(port.typ) else syntax.format_quoted(raw_py)
        case _:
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
        case abt.ReadCapture(abt.StdoutCapture()):
            return f"{tstr} = read(stdout)"
        case abt.ReadCapture(abt.StderrCapture()):
            return f"{tstr} = read(stderr)"
        case abt.ReadCapture() as rc:
            assert isinstance(rc.source, tuple)
            return f"{tstr} = read({syntax.format_quoted(format_template(rc.source))})"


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


def format_needs(needs: abt.Needs) -> NeedsDict:
    """Format a Kernel `Needs` into a 0.2.0 `NeedsDict`."""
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
    return nd


def _format_stages(stages: Sequence[abt.Stage]) -> list[StageDict]:
    out: list[StageDict] = []
    for st in stages:
        match st:
            case abt.StageInput(port, as_name, writable):
                item: schema.StageInputDict = {"input": port, "as": format_template(as_name)}
                if writable:
                    item["writable"] = True
                out.append(item)
            case abt.StageText(name, content):
                out.append({"text": format_template(content), "as": format_template(name)})
            case abt.StageData(port, as_name):
                out.append({"data": port, "as": format_template(as_name)})
            case _:
                assert_never(st)
    return out


def _scaffold_capture(typ: types.Type, name: str) -> abt.Capture:
    base = typ.arms["Some"] if types.is_opt(typ) else typ
    if isinstance(base, types.ListT):
        base = base.elem
    if isinstance(base, (types.FileT, types.DirT)):
        return abt.GlobCapture((f"{name}*",))
    return abt.ReadCapture(abt.StdoutCapture())


def _lift_task(
    task: abt.Task, *, scaffold: bool
) -> tuple[ToolWicDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    match task:
        case abt.CodeTask(name, runtime, fn_ref, inputs, outputs, container, needs, labels, secrets):
            if runtime != "python":
                return None, (
                    syntax.diag_err(
                        diagnostics.Code.E302,
                        f"CodeTask {name!r} uses unsupported runtime {runtime!r}",
                        "Only `python` CodeTasks are supported.",
                    ),
                )
            if not conventions.is_valid_python_fn_ref(fn_ref):
                return None, (
                    syntax.diag_err(
                        diagnostics.Code.E302,
                        f"CodeTask {name!r} uses invalid Python callable {fn_ref!r}",
                        "Use an importable dotted `module.function` path (not `__main__`).",
                    ),
                )
            data: ToolDict = {"tool": name}
            if container is not None:
                data["container"] = container
            if (nd := format_needs(needs)):
                data["needs"] = nd
            if secrets:
                data["secrets"] = sorted(secrets)
            if labels:
                data["labels"] = sorted(labels)
            if inputs:
                data["inputs"] = {p.name: format_port_decl(p) for p in inputs}
            if outputs:
                data["outputs"] = {o.name: _format_type_local(o.typ) for o in outputs}
            data["python"] = fn_ref
            return ToolWicDoc(data), ()
        case abt.OpaqueTask():
            if not scaffold:
                return None, (
                    syntax.diag_err(
                        diagnostics.Code.E301,
                        f"Opaque {task.dialect!r} task {task.name!r} cannot be lifted losslessly to 0.2.0 `.wic`",
                        "Pass `--scaffold` (or `scaffold=True`) to emit an editable 0.2.0 tool stub.",
                    ),
                )
            data = {"tool": task.name}
            if task.container is not None:
                data["container"] = task.container
            if (nd := format_needs(task.needs)):
                data["needs"] = nd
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
        case abt.ExecTask() | abt.ScriptTask():
            pass
        case _:
            assert_never(task)

    data = {"tool": task.name}
    container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
    if container is not None:
        data["container"] = container
    if (nd := format_needs(task.needs)):
        data["needs"] = nd
    if task.env:
        data["env"] = {k: format_template(v) for k, v in task.env}
    if task.secrets:
        data["secrets"] = sorted(task.secrets)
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
    if task.stdin is not None:
        data["stdin"] = f"{task.stdin.port}.{task.stdin.field}" if task.stdin.field else task.stdin.port
    if task.stdout is not None:
        data["stdout"] = format_template(task.stdout)
    if task.stderr is not None:
        data["stderr"] = format_template(task.stderr)

    def _words_or_err(ws: tuple[abt.Word, ...]) -> tuple[str | None, tuple[diagnostics.Diagnostic, ...]]:
        try:
            return format_words(ws), ()
        except _CannotWrite:
            return None, (
                syntax.diag_err(
                    diagnostics.Code.E301,
                    f"Tool {task.name!r} reads a port inside a clause that names the port itself",
                    "Read the item, not the port, inside `{port: ...}`.",
                ),
            )

    if isinstance(task, abt.ExecTask):
        argv = task.cmd.args if isinstance(task.cmd, abt.Entrypoint) else (task.cmd.program, *task.cmd.args)
        words, wdiags = _words_or_err(argv)
        if wdiags or words is None:
            return None, wdiags
        data["entrypoint" if isinstance(task.cmd, abt.Entrypoint) else "command"] = words
    else:
        if task.args:
            args_s, adiags = _words_or_err(task.args)
            if adiags or args_s is None:
                return None, adiags
            data["args"] = args_s
        if task.interp == ("bash", "-euo", "pipefail"):
            data["script"] = task.body
        else:
            data["script"] = {"interp": list(task.interp), "body": task.body}
    return ToolWicDoc(data), ()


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
            return {lbl: _expr_to_val_ref(payload, var_aliases)}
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
    """The list under the reader's `drop_nulls: true` form, else `None`."""
    if not isinstance(expr, abt.FlattenExpr) or not isinstance(expr.expr, abt.MapExpr):
        return None
    mp = expr.expr
    if not isinstance(mp.body, abt.CaseExpr) or mp.body.scrutinee != abt.Var(mp.binder):
        return None
    bodies = {arm.label: (arm.binder, arm.body) for arm in mp.body.arms}
    some = bodies.get("Some")
    null = bodies.get("Null")
    if set(bodies) != {"Some", "Null"} or some is None or null is None:
        return None
    keeps_item = isinstance(some[1], abt.ListExpr) and some[1].items == (abt.Var(some[0]),)
    drops_null = isinstance(null[1], abt.ListExpr) and null[1].items == ()
    return mp.over if keeps_item and drops_null else None


@dataclass(frozen=True, slots=True)
class _Level:
    """One `each:` level: the kernel keys of its items (`binder` or `zip._i`), their lists, and `drop_nulls`."""

    keys: tuple[str, ...]
    overs: tuple[abt.Expr, ...]
    drop_nulls: bool


def _peel_loops(expr: abt.Expr) -> tuple[list[_Level], abt.Expr]:
    levels: list[_Level] = []
    cur = expr
    while isinstance(cur, abt.MapExpr):
        if (dn_src := _is_drop_nulls_over(cur.over)) is not None:
            levels.append(_Level((cur.binder,), (dn_src,), True))
        elif isinstance(cur.over, abt.ZipExpr) and len(cur.over.lists) > 1:
            keys = tuple(f"{cur.binder}._{i}" for i in range(len(cur.over.lists)))
            levels.append(_Level(keys, cur.over.lists, False))
        else:
            levels.append(_Level((cur.binder,), (cur.over,), False))
        cur = cur.body
    return levels, cur


def _yaml_key(value: Any) -> Any:
    """A comparable form of a written value: a tag is kept apart from a plain string, `True` apart from `1`."""
    match value:
        case TaggedScalar():
            return ("tag", syntax.tag_of(value), str(value.value))
        case dict():
            return ("map", tuple((k, _yaml_key(v)) for k, v in value.items()))
        case list():
            return ("list", tuple(_yaml_key(v) for v in value))
        case _:
            return (type(value).__name__, value)


def _is_default_fill(port: abt.PortDecl, arg: abt.Expr) -> bool:
    """`arg` is what the reader gives an unbound port: its default, or null on an `Opt`."""
    if port.default is not None:
        return arg == abt.Lit(port.default, port.typ)
    if types.is_opt(port.typ):
        return arg == abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), port.typ)
    return False


@dataclass(frozen=True, slots=True)
class _Arm:
    """A branch as written: what it runs, its call arguments and how its names are written; else its value."""

    call: abt.CallExpr | None
    names: _Names
    value: abt.Expr | None


def _arm_of(body: abt.Expr, names: _Names) -> _Arm:
    match body:
        case abt.CallExpr():
            return _Arm(body, names, None)
        case abt.InjExpr("Some", abt.CallExpr() as call, as_t) if types.is_opt(as_t):
            return _Arm(call, names, None)
        case abt.InjExpr("Null", _, as_t) if types.is_opt(as_t):
            return _Arm(None, names, None)
        case _ if isinstance(body, _PLAIN_VALUES):
            return _Arm(None, names, body)
        case _:
            raise _CannotWrite(body)


def _merged_in(arms: Sequence[_Arm], items: Mapping[str, str]) -> dict[str, Any]:
    """The one `in:` every branch that runs a tool reads; branches that bind a shared port differently cannot share it."""
    bound: dict[str, Any] = {}
    unbound: set[str] = set()
    for arm in arms:
        if arm.call is None:
            continue
        args = dict(arm.call.args)
        for port in arm.call.target.inputs:
            arg = args[port.name]
            if port.name in items.values() or _is_default_fill(port, arg):
                unbound.add(port.name)
                continue
            written = _expr_to_val_ref(arg, arm.names)
            if port.name in bound and _yaml_key(bound[port.name]) != _yaml_key(written):
                raise _CannotWrite(arm.call)
            bound[port.name] = written
    if unbound & set(bound):
        raise _CannotWrite(arms[0].call)
    return bound


def _calls_in(body: abt.Expr) -> list[abt.CallExpr]:
    match body:
        case abt.CallExpr():
            return [body]
        case abt.CaseExpr(_, arms):
            return [call for arm in arms for call in _calls_in(arm.body)]
        case abt.ChooseExpr(branches, default):
            return [call for br in branches for call in _calls_in(br.body)] + _calls_in(default)
        case abt.InjExpr(_, payload, _) | abt.GuardExpr(_, payload) | abt.TolerateExpr(_, payload):
            return _calls_in(payload)
        case _:
            return []


def _feeds(call: abt.CallExpr, port: str, item_name: str, names: _Names) -> bool:
    """The call gives `port` exactly the item, as the reader does for an item of the port's name."""
    arg = dict(call.args).get(port)
    if arg is None:
        return True
    try:
        written = _expr_to_val_ref(arg, names)
    except _CannotWrite:
        return False
    return bool(_yaml_key(written) == _yaml_key(syntax.tagged("!*", item_name)))


def _item_names(levels: Sequence[_Level], body: abt.Expr, var_aliases: _Names) -> dict[str, str]:
    """A written name for each item: the port every call gives it to, else a name nothing else in the step uses."""
    keys = [key for level in levels for key in level.keys]
    binders = {key.split(".")[0] for key in keys}
    calls = _calls_in(body)
    ports = sorted({p.name for call in calls for p in call.target.inputs})
    taken = set(syntax.RESERVED_PORT_NAMES)
    for var in abt.free_vars_expr(body) - binders:
        written = var_aliases.get(var, var)
        if isinstance(written, str):
            taken.add(written.split(".")[0])
    probe = {key: f"_item{idx}_" for idx, key in enumerate(keys)}
    probe_names: dict[str, str | _Inline] = {**var_aliases, **probe}
    names: dict[str, str] = {}
    for key in keys:
        fed = [p for p in ports if all(_feeds(call, p, probe[key], probe_names) for call in calls)]
        fed = [p for p in fed if p not in taken and p not in names.values()]
        if fed:
            names[key] = fed[0]
            continue
        name = key.replace(".", "")
        while name in taken or name in ports or name in names.values():
            name += "_"
        names[key] = name
    return names


def _write_each(levels: Sequence[_Level], items: Mapping[str, str], names: _Names) -> dict[str, Any]:
    """The nested `each:` block, outermost level first."""
    block: dict[str, Any] = {}
    for level in reversed(levels):
        outer: dict[str, Any] = {items[key]: _expr_to_val_ref(
            over, names) for key, over in zip(level.keys, level.overs)}
        if level.drop_nulls:
            outer["drop_nulls"] = True
        if block:
            outer["each"] = block
        block = outer
    return block


def _run_of(
    call: abt.CallExpr,
    foreign: dict[str, abt.Task | abt.Workflow],
    diags: list[diagnostics.Diagnostic],
    *,
    scaffold: bool,
) -> Any:
    """A callee written in place, or the path of a foreign file kept in `foreign`."""
    target = call.target
    if isinstance(target, abt.OpaqueTask) and isinstance(target.payload, Mapping) and "path" in target.payload and not scaffold:
        foreign_path = str(target.payload["path"])
        foreign[foreign_path] = target
        return foreign_path
    callee: WorkflowWicDoc | ToolWicDoc | None
    if isinstance(target, abt.Workflow):
        callee, callee_diags = _lift_workflow(target, foreign, scaffold=scaffold)
    else:
        callee, callee_diags = _lift_task(target, scaffold=scaffold)
    diags.extend(callee_diags)
    return callee.data if callee is not None else target.name


def _arm_written(
    arm: _Arm, foreign: dict[str, abt.Task | abt.Workflow], diags: list[diagnostics.Diagnostic], *, scaffold: bool
) -> Any:
    if arm.call is not None:
        return {"run": _run_of(arm.call, foreign, diags, scaffold=scaffold)}
    if arm.value is None:
        return None
    return _expr_to_val_ref(arm.value, arm.names)


def _field_root(expr: abt.Expr) -> str | None:
    while isinstance(expr, abt.FieldExpr):
        expr = expr.target
    return expr.name if isinstance(expr, abt.Var) else None


def _reads_path(expr: abt.Expr, target: list[str], names: _Names, skip: str) -> bool:
    """True if `expr` (ignoring `skip`) reads an un-narrowed reference starting with `target`."""
    match expr:
        case abt.Var() | abt.FieldExpr():
            if _field_root(expr) == skip:
                return False
            try:
                written = _expr_to_val_ref(expr, names)
            except _CannotWrite:
                return isinstance(expr, abt.FieldExpr) and _reads_path(expr.target, target, names, skip)
            if isinstance(written, TaggedScalar) and str(written.value).split(".")[:len(target)] == target:
                return True
            return isinstance(expr, abt.FieldExpr) and _reads_path(expr.target, target, names, skip)
        case abt.CallExpr(_, args):
            return any(_reads_path(val, target, names, skip) for _, val in args)
        case abt.ListExpr(items):
            return any(_reads_path(it, target, names, skip) for it in items)
        case abt.RecordExpr(fields):
            return any(_reads_path(val, target, names, skip) for _, val in fields)
        case abt.InjExpr(_, payload) | abt.WidenExpr(payload) | abt.BoxExpr(payload) | abt.UnboxExpr(payload):
            return _reads_path(payload, target, names, skip)
        case _:
            return False


def _match_arms(scrut: abt.Expr, arms: Sequence[abt.CaseArm], names: _Names) -> tuple[Any, list[_Arm]]:
    """`on:` and each case; inside a case that binds a value the matched path means that value, so nothing else
    may read that path there."""
    on = _expr_to_val_ref(scrut, names)
    if not isinstance(on, TaggedScalar):
        raise _CannotWrite(scrut)
    matched = str(on.value)
    target = matched.split(".")
    written_arms: list[_Arm] = []
    for arm in arms:
        if arm.binder != "_" and _reads_path(arm.body, target, names, arm.binder):
            raise _CannotWrite(arm.body)
        arm_names: dict[str, str | _Inline] = dict(names)
        if arm.binder != "_":
            arm_names[arm.binder] = matched
        written_arms.append(_arm_of(arm.body, arm_names))
    return on, written_arms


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
    levels, cur = _peel_loops(cur)
    items = _item_names(levels, cur, var_aliases)
    names: dict[str, str | _Inline] = {**var_aliases, **items}
    if levels:
        step["each"] = _write_each(levels, items, names)

    match cur:
        case abt.CaseExpr(abt.GuardExpr(pred), arms):
            step["when"] = _fmt_pred(pred, names)
            if (some_arm := next((a for a in arms if a.label == "Some"), None)) is not None:
                cur = some_arm.body
        case abt.GuardExpr(pred, body):
            step["when"] = _fmt_pred(pred, names)
            cur = body
    if isinstance(cur, abt.TolerateExpr):
        step["on_failure"] = syntax.format_tolerate_codes(cur.codes)
        cur = cur.body

    runs: list[_Arm] = []
    match cur:
        case abt.CallExpr():
            runs = [_Arm(cur, names, None)]
            step["run"] = _run_of(cur, foreign, diags, scaffold=scaffold)
        case abt.CaseExpr(scrut, arms):
            on, runs = _match_arms(scrut, arms, names)
            cases = {arm.label: _arm_written(run, foreign, diags, scaffold=scaffold) for arm, run in zip(arms, runs)}
            step["match"] = {"on": on, "cases": cases}
        case abt.ChooseExpr(branches, default):
            runs = [_arm_of(br.body, names) for br in branches] + [_arm_of(default, names)]
            choose_arms: list[ChooseArmDict] = []
            for br, run in zip(branches, runs):
                written = _arm_written(run, foreign, diags, scaffold=scaffold)
                if run.call is not None:
                    choose_arms.append({"when": _fmt_pred(br.pred, names), "run": written["run"]})
                else:
                    choose_arms.append({"when": _fmt_pred(br.pred, names), "then": written})
            choose_arms.append({"else": _arm_written(runs[-1], foreign, diags, scaffold=scaffold)})
            step["choose"] = choose_arms
        case abt.FlattenExpr(inner):
            if (dn_src := _is_drop_nulls_over(cur)) is not None:
                step["drop_nulls"] = _expr_to_val_ref(dn_src, names)
            else:
                step["flatten"] = _expr_to_val_ref(inner, names)
        case abt.ProductExpr(lists):
            step["product"] = [_expr_to_val_ref(le, names) for le in lists]
        case abt.GroupByExpr(inner, key):
            step["group_by"] = {"over": _expr_to_val_ref(inner, names), "key": key}
        case abt.JoinExpr(left, right, lk, rk):
            on_val: str | list[str] = lk if lk == rk else [lk, rk]
            step["join"] = {
                "left": _expr_to_val_ref(left, names),
                "right": _expr_to_val_ref(right, names),
                "on": on_val,
            }
        case abt.BoxExpr(inner):
            step["box"] = _expr_to_val_ref(inner, names)
        case abt.UnboxExpr(inner, to_type):
            step["unbox"] = {"value": _expr_to_val_ref(inner, names), "as": _format_type_local(to_type)}
        case _:
            raise _CannotWrite(cur)
    if in_d := _merged_in(runs, items):
        step["in"] = in_d
    return step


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
        needs_whole = (
            b.var in direct_out_of
            or any(oe == abt.Var(b.var) for _, oe in wf.outputs)
            or any(
                b.var in abt.free_vars_expr(other.expr)
                for other in wf.bindings
                if other.var not in skip_vars and other.var != b.var
            )
        )
        if needs_whole:
            whole = direct_out_of.get(b.var) or (b.var if not b.var.startswith("_") else f"{sname}_out")
            var_aliases[b.var] = whole
            for port, pvar in proj.items():
                var_aliases[pvar] = f"{whole}.{port}"
            sdict["out"] = syntax.tagged("!&", whole)
        else:
            for _, out_expr in wf.outputs:
                if (port := _extract_projected_port(out_expr, b.var)) is not None and port not in proj:
                    proj[port] = f"{sname}_{port}"
            if proj:
                sdict["out"] = {p: syntax.tagged("!&", bname) for p, bname in proj.items()}
            elif not b.var.startswith("_step_"):
                bname = b.var if not b.var.startswith("_") else f"{sname}_out"
                var_aliases[b.var] = bname
                sdict["out"] = syntax.tagged("!&", bname)
        steps_map[sname] = sdict

    if steps_map:
        data["steps"] = steps_map

    out_d: dict[str, Any] = {}
    for oname, oexpr in wf.outputs:
        assigned = False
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
