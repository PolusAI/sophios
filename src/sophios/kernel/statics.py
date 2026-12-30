"""Strict-equality static typechecker for the Sophios Kernel (tau_1 == tau_2).

Pure Python standard library: imports only kernel.types and kernel.abt.
Collects pure typed StaticError values in one linear pass (zero CLI prose).
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, TypeAlias, assert_never

from . import abt
from .types import (
    ANY,
    BOOL,
    FLOAT,
    INT,
    STRING,
    AnyT,
    BoolT,
    DirT,
    FileT,
    ListT,
    MapT,
    RecordT,
    SumT,
    Type,
    contains_path,
    is_enum,
    is_file_or_dir,
    is_opt,
    is_scalar,
    opt_elem,
    opt_t,
    refines,
)


@dataclass(frozen=True, slots=True)
class UnboundName:
    """Reference to a variable or task port not declared in lexical scope."""

    name: str
    origin: object | None = None


@dataclass(frozen=True, slots=True)
class DuplicateName:
    """Duplicate input, output, binder, step_id, field, argument, or arm label."""

    name: str
    kind: Literal["input", "output", "binder", "step_id", "field", "arg", "arm", "secret"]
    origin: object | None = None


@dataclass(frozen=True, slots=True)
class TypeMismatch:
    """Violation of strict type equality (tau_1 == tau_2) or refines() in widen."""

    expected: Type | str
    actual: Type | str
    context: str
    origin: object | None = None


@dataclass(frozen=True, slots=True)
class MissingInput:
    """Required call input port omitted from CallExpr.args."""

    target: str
    port: str
    origin: object | None = None


@dataclass(frozen=True, slots=True)
class NonExhaustive:
    """CaseExpr arms do not match exact SumT label set."""

    missing: frozenset[str]
    extra: frozenset[str]
    origin: object | None = None


@dataclass(frozen=True, slots=True)
class BadPredicate:
    """Ill-typed predicate operator, arity, or operand type."""

    reason: str
    origin: object | None = None


StaticError: TypeAlias = UnboundName | DuplicateName | TypeMismatch | MissingInput | NonExhaustive | BadPredicate


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Static check result for a workflow: inferred output types and collected errors."""

    output_types: Mapping[str, Type]
    errors: tuple[StaticError, ...]

    @property
    def ok(self) -> bool:
        """Return True iff zero static errors were found."""
        return not self.errors


@dataclass(slots=True)
class _CheckCtx:
    """Shared checker state: collected errors plus per-identity memos for Workflows and Tasks."""

    errors: list[StaticError] = field(default_factory=list)
    checked_wfs: dict[int, CheckResult] = field(default_factory=dict)
    checked_tasks: set[int] = field(default_factory=set)


_Env: TypeAlias = dict[str, Type | None]


def check_workflow(wf: abt.Workflow) -> CheckResult:
    """Typecheck a closed Workflow in one linear pass over its let-telescope."""
    ctx = _CheckCtx()
    return _check_workflow(ctx, wf)


def check_task(task: abt.Task, origin: object | None = None) -> tuple[StaticError, ...]:
    """Typecheck a standalone Kernel Task (ports, captures, templates, words, staging)."""
    ctx = _CheckCtx()
    _check_task(ctx, task, origin)
    return tuple(ctx.errors)


def _check_workflow(ctx: _CheckCtx, wf: abt.Workflow) -> CheckResult:
    wf_key = id(wf)
    if (cached := ctx.checked_wfs.get(wf_key)) is not None:
        return cached

    local_start = len(ctx.errors)
    env: _Env = {}
    for inp in wf.inputs:
        if inp.name in env:
            ctx.errors.append(DuplicateName(inp.name, "input"))
        else:
            env[inp.name] = inp.typ
            if inp.default is not None and not abt.val_has_type(inp.default, inp.typ):
                ctx.errors.append(TypeMismatch(inp.typ, repr(inp.default), f"input.{inp.name}"))

    seen_ids: set[str] = set()
    for binding in wf.bindings:
        origin = binding.meta.origin
        if binding.meta.step_id in seen_ids:
            ctx.errors.append(DuplicateName(binding.meta.step_id, "step_id", origin))
        else:
            seen_ids.add(binding.meta.step_id)
        inferred = _check_expr(ctx, env, binding.expr, origin)
        if binding.var in env:
            ctx.errors.append(DuplicateName(binding.var, "binder", origin))
        else:
            env[binding.var] = inferred

    seen_outs: dict[str, Type | None] = {}
    for out_name, out_expr in wf.outputs:
        if out_name in seen_outs:
            ctx.errors.append(DuplicateName(out_name, "output"))
            continue
        seen_outs[out_name] = _check_expr(ctx, env, out_expr, None)

    out_types = {k: v for k, v in seen_outs.items() if v is not None}
    result = CheckResult(MappingProxyType(out_types), tuple(ctx.errors[local_start:]))
    ctx.checked_wfs[wf_key] = result
    return result


def check_expr(
    env: Mapping[str, Type], expr: abt.Expr, origin: object | None = None
) -> tuple[Type | None, tuple[StaticError, ...]]:
    """Typecheck a single expression under lexical environment env."""
    ctx = _CheckCtx()
    typed_env: _Env = dict(env)
    return _check_expr(ctx, typed_env, expr, origin), tuple(ctx.errors)


def check_pred(
    env: Mapping[str, Type], pred: abt.Pred, origin: object | None = None
) -> tuple[Type | None, tuple[StaticError, ...]]:
    """Typecheck a single pure predicate under lexical environment env."""
    ctx = _CheckCtx()
    typed_env: _Env = dict(env)
    return _check_pred(ctx, typed_env, pred, origin), tuple(ctx.errors)


def _lookup_var(ctx: _CheckCtx, env: _Env, name: str, origin: object | None) -> Type | None:
    if name not in env:
        ctx.errors.append(UnboundName(name, origin))
        return None
    return env[name]


def _check_pred(ctx: _CheckCtx, env: _Env, pred: abt.Pred, origin: object | None) -> Type | None:
    match pred:
        case abt.PLit(val, of):
            inferred = abt.infer_val_type(val, of)
            if inferred is None:
                ctx.errors.append(BadPredicate("literal inside predicate requires explicit type", origin))
            return inferred
        case abt.PVar(name):
            return _lookup_var(ctx, env, name, origin)
        case abt.PField(target, fld):
            match _check_pred(ctx, env, target, origin):
                case None:
                    return None
                case RecordT() as rec if fld in rec.fields:
                    return rec.fields[fld]
                case RecordT():
                    ctx.errors.append(BadPredicate(f"unknown record field {fld!r}", origin))
                    return None
                case _:
                    ctx.errors.append(BadPredicate(f"field projection {fld!r} requires Record", origin))
                    return None
        case abt.PIndex(target, index):
            t_target = _check_pred(ctx, env, target, origin)
            t_idx = _check_pred(ctx, env, index, origin)
            match (t_target, t_idx):
                case (None, _) | (_, None):
                    return None
                case (ListT(elem), t) if t == INT:
                    return elem
                case (ListT(), _):
                    ctx.errors.append(BadPredicate("list index must be Int", origin))
                    return None
                case (MapT(val_t), t) if t == STRING:
                    return val_t
                case (MapT(), _):
                    ctx.errors.append(BadPredicate("map index must be String", origin))
                    return None
                case _:
                    ctx.errors.append(BadPredicate("index target must be List or Map", origin))
                    return None
        case abt.PLen(target):
            match _check_pred(ctx, env, target, origin):
                case None:
                    return None
                case ListT() | MapT():
                    return INT
                case _:
                    ctx.errors.append(BadPredicate("len() target must be List or Map", origin))
                    return None
        case abt.PHas(target, key):
            t_target = _check_pred(ctx, env, target, origin)
            t_key = _check_pred(ctx, env, key, origin)
            match (t_target, t_key):
                case (None, _) | (_, None):
                    return None
                case (MapT(), t) if t == STRING:
                    return BOOL
                case (MapT(), _):
                    ctx.errors.append(BadPredicate("has() key must be String", origin))
                    return None
                case _:
                    ctx.errors.append(BadPredicate("has() target must be Map", origin))
                    return None
        case abt.PIsTag(target, label):
            match _check_pred(ctx, env, target, origin):
                case None:
                    return None
                case SumT() as sum_t if label in sum_t.arms:
                    return BOOL
                case SumT():
                    ctx.errors.append(BadPredicate(f"unknown Sum label {label!r}", origin))
                    return None
                case _:
                    ctx.errors.append(BadPredicate("is_tag target must be a Sum type", origin))
                    return None
        case abt.PNot(operand):
            op_t = _check_pred(ctx, env, operand, origin)
            if op_t is not None and op_t != BOOL:
                ctx.errors.append(BadPredicate("not operand must be Bool", origin))
                return None
            return BOOL if op_t == BOOL else None
        case abt.PAnd(left, right) | abt.POr(left, right):
            lt = _check_pred(ctx, env, left, origin)
            rt = _check_pred(ctx, env, right, origin)
            if lt is not None and lt != BOOL:
                ctx.errors.append(BadPredicate("boolean operator left operand must be Bool", origin))
            if rt is not None and rt != BOOL:
                ctx.errors.append(BadPredicate("boolean operator right operand must be Bool", origin))
            return BOOL if lt == BOOL and rt == BOOL else None
        case abt.PCmp(op, left, right):
            lt = _check_pred(ctx, env, left, origin)
            rt = _check_pred(ctx, env, right, origin)
            if lt is None or rt is None:
                return None
            if lt != rt:
                ctx.errors.append(BadPredicate(f"comparison {op} requires matching operand types", origin))
                return None
            if op in ("==", "!="):
                if is_scalar(lt) or is_enum(lt):
                    return BOOL
                ctx.errors.append(BadPredicate(f"{op} requires scalar or Enum operands", origin))
                return None
            if lt in (INT, FLOAT):
                return BOOL
            ctx.errors.append(BadPredicate(f"{op} requires Int or Float operands", origin))
            return None
        case _:
            assert_never(pred)


def _check_expr(ctx: _CheckCtx, env: _Env, expr: abt.Expr, origin: object | None) -> Type | None:
    match expr:
        case abt.Var(name):
            return _lookup_var(ctx, env, name, origin)
        case abt.Lit(val, of):
            if (inferred := abt.infer_val_type(val, of)) is None:
                ctx.errors.append(TypeMismatch("explicit `of` type", "untyped literal", "lit", origin))
            return inferred
        case abt.RecordExpr(field_exprs):
            seen: dict[str, Type | None] = {}
            ok = True
            for name, fexpr in field_exprs:
                if name in seen:
                    ctx.errors.append(DuplicateName(name, "field", origin))
                    ok = False
                else:
                    ft = _check_expr(ctx, env, fexpr, origin)
                    seen[name] = ft
                    if ft is None:
                        ok = False
            if not ok:
                return None
            return RecordT({k: v for k, v in seen.items() if v is not None})
        case abt.FieldExpr(target, fld):
            match _check_expr(ctx, env, target, origin):
                case None:
                    return None
                case RecordT() as rec if fld in rec.fields:
                    return rec.fields[fld]
                case RecordT() as rec:
                    ctx.errors.append(TypeMismatch(f"field {fld!r}", rec, "field", origin))
                    return None
                case other:
                    ctx.errors.append(TypeMismatch("Record", other, f"field.{fld}", origin))
                    return None
        case abt.ListExpr(items, elem_t):
            ok = True
            for item in items:
                item_t = _check_expr(ctx, env, item, origin)
                if item_t is None:
                    ok = False
                elif item_t != elem_t:
                    ctx.errors.append(TypeMismatch(elem_t, item_t, "list", origin))
                    ok = False
            return ListT(elem_t) if ok else None
        case abt.InjExpr(label, payload, as_type):
            arm_t = as_type.arms.get(label)
            payload_t = _check_expr(ctx, env, payload, origin)
            if arm_t is None:
                ctx.errors.append(TypeMismatch(as_type, f"label {label!r}", "inj", origin))
                return None
            if payload_t is None:
                return None
            if payload_t != arm_t:
                ctx.errors.append(TypeMismatch(arm_t, payload_t, f"inj.{label}", origin))
                return None
            return as_type
        case abt.WidenExpr(inner, to_type):
            inner_t = _check_expr(ctx, env, inner, origin)
            if inner_t is None:
                return None
            if not refines(inner_t, to_type):
                ctx.errors.append(TypeMismatch(to_type, inner_t, "widen", origin))
                return None
            return to_type
        case abt.BoxExpr(inner):
            return ANY if _check_expr(ctx, env, inner, origin) is not None else None
        case abt.UnboxExpr(inner, to_type):
            match _check_expr(ctx, env, inner, origin):
                case None:
                    return None
                case AnyT():
                    return to_type
                case other:
                    ctx.errors.append(TypeMismatch(ANY, other, "unbox", origin))
                    return None
        case abt.CallExpr():
            return _check_call(ctx, env, expr, origin)
        case abt.CaseExpr():
            return _check_case(ctx, env, expr, origin)
        case abt.GuardExpr(pred, body):
            pt = _check_pred(ctx, env, pred, origin)
            bt = _check_expr(ctx, env, body, origin)
            if pt is not None and pt != BOOL:
                ctx.errors.append(BadPredicate("guard predicate must have type Bool", origin))
                return None
            return opt_t(bt) if pt == BOOL and bt is not None else None
        case abt.ChooseExpr(branches, default):
            dt = _check_expr(ctx, env, default, origin)
            ok = dt is not None
            for br in branches:
                pt = _check_pred(ctx, env, br.pred, origin)
                if pt != BOOL:
                    if pt is not None:
                        ctx.errors.append(BadPredicate("choose branch predicate must have type Bool", origin))
                    ok = False
                bt = _check_expr(ctx, env, br.body, origin)
                if bt is None:
                    ok = False
                elif dt is not None and bt != dt:
                    ctx.errors.append(TypeMismatch(dt, bt, "choose", origin))
                    ok = False
            return dt if ok else None
        case abt.TolerateExpr(codes, body):
            ok = bool(codes) and 0 not in codes
            if not ok:
                ctx.errors.append(
                    TypeMismatch("non-empty non-zero FailureCodes", str(sorted(codes)), "tolerate", origin)
                )
            bt = _check_expr(ctx, env, body, origin)
            return opt_t(bt) if ok and bt is not None else None
        case abt.AfterExpr(deps, body):
            missing = [d for d in deps if d not in env]
            ctx.errors.extend(UnboundName(d, origin) for d in missing)
            bt = _check_expr(ctx, env, body, origin)
            return bt if not missing else None
        case abt.MapExpr(binder, body, over):
            match _check_expr(ctx, env, over, origin):
                case None:
                    return None
                case ListT(elem_t):
                    bt = _check_expr(ctx, env | {binder: elem_t}, body, origin)
                    return ListT(bt) if bt is not None else None
                case other:
                    ctx.errors.append(TypeMismatch("List", other, "map.over", origin))
                    return None
        case abt.ZipExpr(lists) | abt.ProductExpr(lists):
            tag = "zip" if isinstance(expr, abt.ZipExpr) else "product"
            if not lists:
                ctx.errors.append(TypeMismatch("non-empty list arguments", "empty", tag, origin))
                return None
            fields_map: dict[str, Type] = {}
            ok = True
            for i, le in enumerate(lists):
                match _check_expr(ctx, env, le, origin):
                    case None:
                        ok = False
                    case ListT(elem_t):
                        fields_map[f"_{i}"] = elem_t
                    case other:
                        ctx.errors.append(TypeMismatch("List", other, f"{tag}[{i}]", origin))
                        ok = False
            return ListT(RecordT(fields_map)) if ok else None
        case abt.FlattenExpr(inner):
            match _check_expr(ctx, env, inner, origin):
                case None:
                    return None
                case ListT(ListT() as inner_list):
                    return inner_list
                case other:
                    ctx.errors.append(TypeMismatch("List(List(tau))", other, "flatten", origin))
                    return None
        case abt.GroupByExpr(inner, key):
            match _check_expr(ctx, env, inner, origin):
                case None:
                    return None
                case ListT(RecordT() as rec) as list_t if rec.fields.get(key) in (INT, STRING):
                    return ListT(RecordT({"key": rec.fields[key], "items": list_t}))
                case ListT(RecordT() as rec):
                    actual_k = rec.fields.get(key) or key
                    ctx.errors.append(TypeMismatch("Int or String key field", actual_k, "group_by", origin))
                    return None
                case other:
                    ctx.errors.append(TypeMismatch("List(Record)", other, "group_by", origin))
                    return None
        case abt.JoinExpr(left, right, lk, rk):
            match (_check_expr(ctx, env, left, origin), _check_expr(ctx, env, right, origin)):
                case (None, _) | (_, None):
                    return None
                case (ListT(RecordT() as lr), ListT(RecordT() as rr)):
                    lkt = lr.fields.get(lk)
                    rkt = rr.fields.get(rk)
                    if lkt not in (INT, STRING):
                        ctx.errors.append(TypeMismatch("Int or String key", lkt or lk, "join.left", origin))
                        return None
                    if rkt != lkt or lkt is None:
                        ctx.errors.append(TypeMismatch(lkt or "key", rkt or rk, "join.right", origin))
                        return None
                    return ListT(RecordT({"key": lkt, "left": lr, "right": rr}))
                case (lt, rt):
                    bad = lt if not isinstance(lt, ListT) or not isinstance(lt.elem, RecordT) else rt
                    ctx.errors.append(TypeMismatch("List(Record)", bad, "join", origin))
                    return None
        case abt.LoopExpr(init, max_iters, binder, until, body):
            ok = max_iters >= 1
            if not ok:
                ctx.errors.append(TypeMismatch("max_iters >= 1", str(max_iters), "loop", origin))
            if (init_t := _check_expr(ctx, env, init, origin)) is None:
                return None
            loop_env = env | {binder: init_t}
            ut = _check_pred(ctx, loop_env, until, origin)
            if ut != BOOL:
                if ut is not None:
                    ctx.errors.append(BadPredicate("loop until predicate must have type Bool", origin))
                ok = False
            bt = _check_expr(ctx, loop_env, body, origin)
            if bt is None or bt != init_t:
                if bt is not None:
                    ctx.errors.append(TypeMismatch(init_t, bt, "loop.body", origin))
                ok = False
            return init_t if ok else None
        case _:
            assert_never(expr)


def _is_glob_target(typ: Type) -> bool:
    match typ:
        case FileT() | DirT():
            return True
        case ListT(FileT() | DirT()):
            return True
        case SumT() as sum_t if is_opt(sum_t):
            return isinstance(sum_t.arms["Some"], (FileT, DirT))
        case _:
            return False


def _is_path_target(typ: Type) -> bool:
    """True iff `typ` is `File`, `Dir`, `Opt(File)`, or `Opt(Dir)`."""
    return isinstance(opt_elem(typ) or typ, (FileT, DirT))


def _resolve_port_ref(
    ctx: _CheckCtx,
    ports: Mapping[str, Type],
    ref: abt.PortRef,
    task_name: str,
    origin: object | None,
    *,
    unwrap_opt: bool = False,
) -> Type | None:
    if ref.port == "runtime" and ref.field in ("cores", "memory"):
        return INT
    if (pt := ports.get(ref.port)) is None:
        ctx.errors.append(UnboundName(ref.port, origin))
        return None
    base = pt.arms["Some"] if (unwrap_opt and is_opt(pt)) else pt
    if ref.field is None:
        return base
    match base:
        case FileT() if ref.field in ("basename", "nameroot", "nameext"):
            return STRING
        case DirT() if ref.field == "basename":
            return STRING
        case SumT() if is_file_or_dir(base) and ref.field == "basename":
            return STRING
        case RecordT() if ref.field in base.fields:
            return base.fields[ref.field]
        case _:
            ctx.errors.append(TypeMismatch(f"valid field {ref.field!r}", pt, f"task.{task_name}.{ref.port}", origin))
            return None


def _check_port_ref(
    ctx: _CheckCtx,
    ports: Mapping[str, Type],
    ref: abt.PortRef,
    task_name: str,
    origin: object | None,
    *,
    unwrap_opt: bool = False,
) -> None:
    rt = _resolve_port_ref(ctx, ports, ref, task_name, origin, unwrap_opt=unwrap_opt)
    if rt is None:
        return
    if not (is_scalar(rt) or is_enum(rt) or is_file_or_dir(rt)):
        ctx.errors.append(TypeMismatch("scalar, Enum, File, or Dir", rt, f"task.{task_name}.{ref.port}", origin))


def _check_template(
    ctx: _CheckCtx, ports: Mapping[str, Type], tmpl: abt.Template, task_name: str, origin: object | None
) -> None:
    for part in tmpl:
        if isinstance(part, abt.PortRef):
            _check_port_ref(ctx, ports, part, task_name, origin, unwrap_opt=False)


def _claim_word_binder(
    ctx: _CheckCtx, ports: Mapping[str, Type], used: set[str], binder: str, origin: object | None
) -> None:
    if binder == "runtime" or binder in ports or binder in used:
        ctx.errors.append(DuplicateName(binder, "binder", origin))
    used.add(binder)


def _check_word(
    ctx: _CheckCtx,
    ports: Mapping[str, Type],
    used: set[str],
    word: abt.Word,
    task_name: str,
    origin: object | None,
) -> None:
    match word:
        case abt.LitWord():
            return
        case abt.HoleWord(ref):
            _check_port_ref(ctx, ports, ref, task_name, origin)
        case abt.JoinWord(parts):
            for part in parts:
                _check_word(ctx, ports, used, part, task_name, origin)
        case abt.FlagWord(src, words):
            st = _resolve_port_ref(ctx, ports, src, task_name, origin)
            is_opt_bool = is_opt(st) and isinstance(st.arms["Some"], BoolT)
            if st is not None and not isinstance(st, BoolT) and not is_opt_bool:
                ctx.errors.append(TypeMismatch("Bool or Opt(Bool)", st, f"task.{task_name}.flag.{src.port}", origin))
            for inner in words:
                _check_word(ctx, ports, used, inner, task_name, origin)
        case abt.OptWord(src, binder, words):
            st = _resolve_port_ref(ctx, ports, src, task_name, origin)
            inner_t: Type | None = None
            if st is not None:
                if is_opt(st):
                    inner_t = st.arms["Some"]
                else:
                    ctx.errors.append(TypeMismatch("Opt", st, f"task.{task_name}.opt.{src.port}", origin))
            _claim_word_binder(ctx, ports, used, binder, origin)
            sub_ports = dict(ports) | ({binder: inner_t} if inner_t is not None else {})
            for inner in words:
                _check_word(ctx, sub_ports, used, inner, task_name, origin)
        case abt.RepeatWord(src, binder, words):
            st = _resolve_port_ref(ctx, ports, src, task_name, origin)
            elem_t: Type | None = None
            if st is not None:
                if isinstance(st, ListT):
                    elem_t = st.elem
                else:
                    ctx.errors.append(TypeMismatch("List", st, f"task.{task_name}.repeat.{src.port}", origin))
            _claim_word_binder(ctx, ports, used, binder, origin)
            sub_ports = dict(ports) | ({binder: elem_t} if elem_t is not None else {})
            for inner in words:
                _check_word(ctx, sub_ports, used, inner, task_name, origin)
        case _:
            assert_never(word)


def _has_multi_format_file(typ: Type) -> bool:
    match typ:
        case FileT(fmts):
            return len(fmts) > 1
        case DirT(of=elem):
            return elem is not None and _has_multi_format_file(elem)
        case ListT(elem):
            return _has_multi_format_file(elem)
        case MapT(val_t):
            return _has_multi_format_file(val_t)
        case RecordT(items) | SumT(items):
            return any(_has_multi_format_file(t) for _, t in items)
        case _:
            return False


def _is_env_ident(name: str) -> bool:
    """Return True iff `name` matches `[A-Za-z_][A-Za-z0-9_]*`."""
    return (
        bool(name)
        and name[0].isascii()
        and (name[0].isalpha() or name[0] == "_")
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in name[1:])
    )


def _check_secrets(
    ctx: _CheckCtx,
    task_name: str,
    secrets: frozenset[str],
    env_keys: frozenset[str],
    origin: object | None,
) -> None:
    for sec in sorted(secrets):
        if not _is_env_ident(sec):
            ctx.errors.append(
                TypeMismatch(
                    "valid secret identifier [A-Za-z_][A-Za-z0-9_]*",
                    repr(sec),
                    f"task.{task_name}.secrets",
                    origin,
                )
            )
        elif sec in env_keys:
            ctx.errors.append(DuplicateName(sec, "secret", origin))


def _check_task(ctx: _CheckCtx, task: abt.Task, origin: object | None) -> None:
    task_key = id(task)
    if task_key in ctx.checked_tasks:
        return
    ctx.checked_tasks.add(task_key)

    ports: dict[str, Type] = {}
    for inp in task.inputs:
        if inp.name in ports:
            ctx.errors.append(DuplicateName(inp.name, "input", origin))
        else:
            ports[inp.name] = inp.typ
            if inp.default is not None and not abt.val_has_type(inp.default, inp.typ):
                ctx.errors.append(TypeMismatch(inp.typ, repr(inp.default), f"task.{task.name}.{inp.name}", origin))

    seen_outs: set[str] = set()
    for out in task.outputs:
        if out.name in seen_outs:
            ctx.errors.append(DuplicateName(out.name, "output", origin))
        else:
            seen_outs.add(out.name)
        if out.capture is not None and _has_multi_format_file(out.typ):
            ctx.errors.append(
                TypeMismatch("single-format or untyped File", out.typ, f"task.{task.name}.{out.name}", origin)
            )
        match out.capture:
            case None:
                pass
            case abt.StdoutCapture() | abt.StderrCapture():
                if not isinstance(out.typ, FileT):
                    ctx.errors.append(TypeMismatch("File", out.typ, f"task.{task.name}.{out.name}", origin))
            case abt.ReadCapture(src):
                if isinstance(src, tuple):
                    _check_template(ctx, ports, src, task.name, origin)
                if contains_path(out.typ):
                    ctx.errors.append(
                        TypeMismatch("non-path data type (no File or Dir)", out.typ,
                                     f"task.{task.name}.{out.name}", origin)
                    )
            case abt.GlobCapture(pattern):
                _check_template(ctx, ports, pattern, task.name, origin)
                if not _is_glob_target(out.typ):
                    ctx.errors.append(
                        TypeMismatch(
                            "File, Dir, Opt, or List of File/Dir", out.typ, f"task.{task.name}.{out.name}", origin
                        )
                    )
            case abt.PathCapture(path):
                _check_template(ctx, ports, path, task.name, origin)
                if not _is_path_target(out.typ):
                    ctx.errors.append(
                        TypeMismatch(
                            "File, Dir, Opt(File), or Opt(Dir)", out.typ, f"task.{task.name}.{out.name}", origin
                        )
                    )

    match task:
        case abt.ExecTask() | abt.ScriptTask():
            _check_secrets(ctx, task.name, task.secrets, frozenset(k for k, _ in task.env), origin)
            for _, env_tmpl in task.env:
                _check_template(ctx, ports, env_tmpl, task.name, origin)
            for stg in task.stage:
                match stg:
                    case abt.StageInput(port, as_name):
                        if port not in ports:
                            ctx.errors.append(UnboundName(port, origin))
                        elif not isinstance(ports[port], (FileT, DirT)):
                            ctx.errors.append(
                                TypeMismatch("File or Dir", ports[port], f"task.{task.name}.stage.{port}", origin)
                            )
                        _check_template(ctx, ports, as_name, task.name, origin)
                    case abt.StageText(name, content):
                        _check_template(ctx, ports, name, task.name, origin)
                        _check_template(ctx, ports, content, task.name, origin)
                    case abt.StageData(port, as_name):
                        if port not in ports:
                            ctx.errors.append(UnboundName(port, origin))
                        elif contains_path(ports[port]):
                            ctx.errors.append(
                                TypeMismatch(
                                    "non-path data type (no File or Dir)",
                                    ports[port],
                                    f"task.{task.name}.stage.{port}",
                                    origin,
                                )
                            )
                        _check_template(ctx, ports, as_name, task.name, origin)
                    case _:
                        assert_never(stg)
            if task.stdin is not None:
                st_in = _resolve_port_ref(ctx, ports, task.stdin, task.name, origin)
                if st_in is not None and not isinstance(st_in, FileT):
                    ctx.errors.append(TypeMismatch("File", st_in, f"task.{task.name}.stdin", origin))
            if task.stdout is not None:
                _check_template(ctx, ports, task.stdout, task.name, origin)
            if task.stderr is not None:
                _check_template(ctx, ports, task.stderr, task.name, origin)
        case abt.CodeTask(name, runtime, fn_ref, _, outputs):
            _check_secrets(ctx, name, task.secrets, frozenset(), origin)
            if not runtime.strip():
                ctx.errors.append(TypeMismatch("non-empty runtime", runtime, f"task.{name}.runtime", origin))
            if not fn_ref.strip():
                ctx.errors.append(TypeMismatch("non-empty fn_ref", fn_ref, f"task.{name}.fn_ref", origin))
            for out in outputs:
                if out.capture is not None:
                    ctx.errors.append(
                        TypeMismatch(
                            "bare output type (no capture)", repr(out.capture), f"task.{name}.{out.name}", origin
                        )
                    )
        case abt.OpaqueTask():
            pass
        case _:
            assert_never(task)

    match task:
        case abt.ExecTask(cmd=cmd):
            used_word_binders: set[str] = set()
            match cmd:
                case abt.Command(program, args):
                    _check_word(ctx, ports, used_word_binders, program, task.name, origin)
                    for arg in args:
                        _check_word(ctx, ports, used_word_binders, arg, task.name, origin)
                case abt.Entrypoint(_, args):
                    for arg in args:
                        _check_word(ctx, ports, used_word_binders, arg, task.name, origin)
        case abt.ScriptTask(args=script_args) if script_args:
            used_script_binders: set[str] = set()
            for arg in script_args:
                _check_word(ctx, ports, used_script_binders, arg, task.name, origin)
        case _:
            pass


def _check_call(ctx: _CheckCtx, env: _Env, expr: abt.CallExpr, origin: object | None) -> Type | None:
    target = expr.target
    input_map = {p.name: p.typ for p in target.inputs}
    if isinstance(target, abt.Workflow):
        sub = _check_workflow(ctx, target)
        out_rec = RecordT(sub.output_types) if sub.ok else None
    else:
        _check_task(ctx, target, origin)
        out_rec = RecordT({o.name: o.typ for o in target.outputs})

    seen: dict[str, Type | None] = {}
    ok = out_rec is not None
    for name, arg_expr in expr.args:
        if name in seen:
            ctx.errors.append(DuplicateName(name, "arg", origin))
            ok = False
        else:
            seen[name] = _check_expr(ctx, env, arg_expr, origin)

    for req in input_map:
        if req not in seen:
            ctx.errors.append(MissingInput(target.name, req, origin))
            ok = False

    for name, arg_t in seen.items():
        if (exp_t := input_map.get(name)) is None:
            ctx.errors.append(
                TypeMismatch(f"known port of {target.name}", f"unexpected arg {name!r}", f"call.{target.name}", origin)
            )
            ok = False
        elif arg_t is None:
            ok = False
        elif arg_t != exp_t:
            ctx.errors.append(TypeMismatch(exp_t, arg_t, f"call.{target.name}.{name}", origin))
            ok = False
    return out_rec if ok else None


def _check_case(ctx: _CheckCtx, env: _Env, expr: abt.CaseExpr, origin: object | None) -> Type | None:
    scrut_t = _check_expr(ctx, env, expr.scrutinee, origin)
    if scrut_t is None:
        return None
    if not isinstance(scrut_t, SumT):
        ctx.errors.append(TypeMismatch("Sum", scrut_t, "case", origin))
        return None

    seen_labels: set[str] = set()
    dup = False
    for arm in expr.arms:
        if arm.label in seen_labels:
            ctx.errors.append(DuplicateName(arm.label, "arm", origin))
            dup = True
        seen_labels.add(arm.label)

    expected = frozenset(scrut_t.arms)
    missing = expected - seen_labels
    extra = frozenset(seen_labels) - expected
    if missing or extra:
        ctx.errors.append(NonExhaustive(missing, extra, origin))

    result_t: Type | None = None
    ok = not dup and not missing and not extra
    for arm in expr.arms:
        if (pt := scrut_t.arms.get(arm.label)) is None:
            continue
        arm_t = _check_expr(ctx, env | {arm.binder: pt}, arm.body, origin)
        if arm_t is None:
            ok = False
        elif result_t is None:
            result_t = arm_t
        elif arm_t != result_t:
            ctx.errors.append(TypeMismatch(result_t, arm_t, f"case.{arm.label}", origin))
            ok = False
    return result_t if ok else None
