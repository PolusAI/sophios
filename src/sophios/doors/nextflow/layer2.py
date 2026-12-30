"""Layer 2: Unified `Ch[A, T]` 7-combinator workflow compiler for Nextflow DSL2.

Every ABT expression compiles into a Nextflow channel denoting a finite partial map
`m : A -> T` over an active key domain `A`:
- `Rank.RANK_0`: `A subseteq {•}` (singleton key erased; unbranched channels are ValueChannels).
- `Rank.RANK_1`: `A subseteq N` (or `N*` for nested `each`), carried as `tuple(_k, v)`.

The 7 primitive combinators (`const`, `lift`, `map`, `pair`, `split`, `merge`, `scatter`/`gather`)
lower 100% of Kernel ABT uniformly on top of Layer-1 processes.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, assert_never

from sophios.doors.protocols import child_exprs, lower_code_task, sanitize_ident
from sophios.kernel import abt, statics, types
from .audit import find_service_output_folders
from .codec import (
    NF_PARSER_MSG,
    alloc_ident,
    bundle_runtime_helpers,
    is_valid_nf_output_name,
    type_spec,
)
from .layer1 import Layer1Emitter, PortKind, Rank, g_lit, g_str, val_groovy

__all__ = ["Layer2Compiler"]

_INLINE_HELPER_LINE_LIMIT = 120


@dataclass(frozen=True, slots=True)
class _Ctx:
    """Active key domain context for Layer-2 channel lowering."""

    rank: Rank
    active: str | None  # None iff unbranched RANK_0; `true` channel iff branched RANK_0; `_k` channel iff RANK_1
    list_keys: bool = False

    @property
    def guarded(self) -> bool:
        return self.rank is Rank.RANK_0 and self.active is not None


@dataclass(frozen=True, slots=True)
class _Ch:
    """Compiled channel handle carrying its static Kernel type, rank, and optional direct port map."""

    expr: str
    typ: types.Type
    rank: Rank
    guarded: bool = False
    ports: Mapping[str, str] | None = None


def _needs_combine_box(typ: types.Type) -> bool:
    """Nextflow `.combine()` flattens `List` items, so `ListT` and `AnyT` are boxed in `['_v': x]`."""
    return isinstance(typ, (types.ListT, types.AnyT))


def _has_nested_map(expr: abt.Expr) -> bool:
    if isinstance(expr, abt.MapExpr):
        return True
    if isinstance(expr, abt.CallExpr) and isinstance(expr.target, abt.Workflow):
        if any(_has_nested_map(b.expr) for b in expr.target.bindings) or any(
            _has_nested_map(oe) for _, oe in expr.target.outputs
        ):
            return True
    return any(_has_nested_map(ch) for ch in child_exprs(expr))


def _render_pred_groovy(pred: abt.Pred, var_map: Mapping[str, str]) -> str:
    match pred:
        case abt.PLit(val):
            return val_groovy(val)
        case abt.PVar(name):
            return var_map[name]
        case abt.PField(target, field):
            return f"({_render_pred_groovy(target, var_map)})[{g_str(field)}]"
        case abt.PIndex(target, idx):
            return f"_nf_index({_render_pred_groovy(target, var_map)}, {_render_pred_groovy(idx, var_map)})"
        case abt.PLen(target):
            return f"(({_render_pred_groovy(target, var_map)}).size())"
        case abt.PHas(target, key):
            return f"(({_render_pred_groovy(target, var_map)}).containsKey({_render_pred_groovy(key, var_map)}))"
        case abt.PNot(inner):
            return f"(!({_render_pred_groovy(inner, var_map)}))"
        case abt.PAnd(left, right):
            return f"(({_render_pred_groovy(left, var_map)}) && ({_render_pred_groovy(right, var_map)}))"
        case abt.POr(left, right):
            return f"(({_render_pred_groovy(left, var_map)}) || ({_render_pred_groovy(right, var_map)}))"
        case abt.PCmp(op, left, right):
            return f"_nf_cmp({g_str(op)}, {_render_pred_groovy(left, var_map)}, {_render_pred_groovy(right, var_map)})"
        case abt.PIsTag(target, label):
            return f"(({_render_pred_groovy(target, var_map)}).__tag__ == {g_str(label)})"
        case _:
            assert_never(pred)


def _has_companion_type(typ: types.Type) -> bool:
    """Return True iff `typ` contains `FileT` with declared companions."""
    match typ:
        case types.FileT(companions=comps):
            return bool(comps)
        case types.ListT(elem) | types.MapT(elem):
            return _has_companion_type(elem)
        case types.RecordT():
            return any(_has_companion_type(ft) for ft in typ.fields.values())
        case types.SumT():
            return any(_has_companion_type(at) for at in typ.arms.values())
        case types.DirT(_, of) if of is not None:
            return _has_companion_type(of)
        case _:
            return False


def _expr_may_carry_companions(expr: abt.Expr, env: Mapping[str, _Ch]) -> bool:
    """Return True if `expr` may evaluate to a `File` carrying runtime companions."""
    match expr:
        case abt.Var(name):
            return name in env and _has_companion_type(env[name].typ)
        case abt.UnboxExpr():
            return True
        case abt.CallExpr(target, _):
            if isinstance(target, abt.Workflow):
                return any(_has_companion_type(t) for t in statics.check_workflow(target).output_types.values())
            return any(_has_companion_type(o.typ) for o in target.outputs)
        case abt.CaseExpr(_, arms):
            return any(_expr_may_carry_companions(arm.body, env) for arm in arms)
        case _:
            return any(_expr_may_carry_companions(ch, env) for ch in child_exprs(expr))


def _combine_rhs(ch_expr: str, typ: types.Type) -> tuple[str, str]:
    """Box `List`/`Any` channels for `.combine()` and return `(rhs_channel, unwrapped_var)`."""
    if _needs_combine_box(typ):
        return f"{ch_expr}.map {{ _x -> ['_v': _x] }}", "_b._v"
    return ch_expr, "_b"


def _stage_port_exprs(kind: PortKind, var: str) -> list[str]:
    """Return Groovy staging expression(s) converting one native port value `var` for a Layer-1 process."""
    match kind:
        case PortKind.VAL:
            return [var]
        case PortKind.PATH:
            return [f"_nf_require_path({var})"]
        case PortKind.COMP_FILE:
            return [f"_nf_stage_file({var})"]
        case PortKind.OPT_PATH:
            return [f"({var}.__tag__ == 'Some' ? _nf_require_path({var}.__val__) : [])"]
        case PortKind.LIST_PATH:
            return [f"({var}.collect {{ _it -> _nf_require_path(_it) }})"]
        case PortKind.OPT_LIST_PATH:
            return [
                f"({var}.__tag__ == 'Some')",
                f"({var}.__tag__ == 'Some' ? {var}.__val__.collect {{ _it -> _nf_require_path(_it) }} : [])",
            ]
        case PortKind.WRITABLE_DIR:
            return [f"({var}.toString().tokenize('/').last())", f"({var}.exists() ? {var} : [])"]
        case _:
            assert_never(kind)


def _needs_wire_helper(typ: types.Type) -> bool:
    """Return True iff `typ` contains `FileT`, `DirT`, `FloatT`, `MapT`, `SumT`, or `AnyT` needing `_nf_to_wire`."""
    match typ:
        case types.BoolT() | types.IntT() | types.StringT():
            return False
        case types.ListT(elem):
            return _needs_wire_helper(elem)
        case types.RecordT():
            return any(_needs_wire_helper(ft) for ft in typ.fields.values())
        case _:
            return True


class Layer2Compiler:
    """Unified Layer-2 `Ch[A, T]` compiler lowering any Kernel `Workflow` to Nextflow DSL2."""

    def __init__(self, *, engine: str = "docker", service: bool = False, record: bool = True) -> None:
        self._service = service
        self._record = record
        self.l1 = Layer1Emitter(engine=engine)
        self._counter = 0
        self._wf_seq = 0
        self._wf_blocks: list[str] = []
        self._cur_step_label = ""
        self._cur_labels: frozenset[str] = frozenset()

    def _fresh(self, prefix: str = "v") -> str:
        self._counter += 1
        return f"_{prefix}_{self._counter}"

    # ------------------------------------------------------------------
    # The 7 Layer-2 `Ch[A, T]` combinators
    # ------------------------------------------------------------------

    def _const(self, val_expr: str, typ: types.Type, ctx: _Ctx) -> _Ch:
        """Combinator 1 (`const`): lift a constant value into `ctx`'s active domain."""
        if ctx.rank is Rank.RANK_0 and not ctx.guarded:
            return _Ch(f"Channel.value({val_expr})", typ, Rank.RANK_0, guarded=False)
        assert ctx.active is not None
        if ctx.rank is Rank.RANK_0:
            return _Ch(f"{ctx.active}.map {{ _t -> {val_expr} }}", typ, Rank.RANK_0, guarded=True)
        return _Ch(f"{ctx.active}.map {{ _k -> [_k, {val_expr}] }}", typ, Rank.RANK_1)

    def _map_raw(
        self, src_expr: str, var: str, body: str, ctx: _Ctx, lines: list[str], prefix: str
    ) -> str:
        """Emit one rank-polymorphic `.map` transforming payload `var -> body`."""
        out = self._fresh(prefix)
        if ctx.rank is Rank.RANK_0:
            lines.append(f"    {out} = {src_expr}.map {{ {var} -> {body} }}")
        else:
            lines.append(f"    {out} = {src_expr}.map {{ _k, {var} -> [_k, {body}] }}")
        return out

    def _materialize(self, ch: _Ch, lines: list[str], ctx: _Ctx) -> _Ch:
        """Ensure `ch` has a concrete channel expression (packing `ch.ports` into a Record Map if lazy)."""
        if ch.expr:
            return ch
        assert ch.ports is not None and isinstance(ch.typ, types.RecordT)
        port_items = list(ch.ports.items())
        if not port_items:
            return self._const("[:]", ch.typ, ctx)
        port_chs = [_Ch(pe, ch.typ.fields[pn], ch.rank, ch.guarded) for pn, pe in port_items]
        paired = self._pair_chs(port_chs, lines, ctx)
        fields_lit = ", ".join(f"{g_str(pn)}: _arr[{idx}]" for idx, (pn, _) in enumerate(port_items))
        out = self._map_raw(paired, "_arr", f"[{fields_lit}]", ctx, lines, "rec")
        return _Ch(out, ch.typ, ctx.rank, ctx.guarded, ch.ports)

    def _mat(self, expr: abt.Expr, env: Mapping[str, _Ch], lines: list[str], ctx: _Ctx) -> _Ch:
        return self._materialize(self._lower_expr(expr, env, lines, ctx), lines, ctx)

    def _lift(self, ch: _Ch, lines: list[str], ctx: _Ctx) -> _Ch:
        """Combinator 2 (`lift`): broadcast an outer channel into `ctx`'s active domain."""
        same_domain = ch.rank == ctx.rank and ch.guarded == ctx.guarded
        ch = self._materialize(ch, lines, ctx if same_domain else _Ctx(ch.rank, None))
        if ch.rank == ctx.rank:
            if ctx.rank is Rank.RANK_0:
                if not ctx.guarded or ch.guarded:
                    return ch
                assert ctx.active is not None
                rhs, val_e = _combine_rhs(ch.expr, ch.typ)
                out = self._fresh("lft")
                lines.append(f"    {out} = {ctx.active}.combine({rhs}).map {{ _t, _b -> {val_e} }}")
                return _Ch(out, ch.typ, Rank.RANK_0, guarded=True)
            assert ctx.active is not None
            out = self._fresh("aln")
            lines.append(
                f"    {out} = {ctx.active}.map {{ _k -> [_k, true] }}.join({ch.expr}).map {{ _k, _t, _v -> [_k, _v] }}"
            )
            return _Ch(out, ch.typ, Rank.RANK_1)
        assert ch.rank is Rank.RANK_0 and ctx.rank is Rank.RANK_1 and ctx.active is not None
        rhs, val_e = _combine_rhs(ch.expr, ch.typ)
        out = self._fresh("bcast")
        lines.append(
            f"    {out} = {ctx.active}.map {{ _k -> ['_k': _k] }}"
            f".combine({rhs}).map {{ _kb, _b -> [_kb._k, {val_e}] }}"
        )
        return _Ch(out, ch.typ, Rank.RANK_1)

    def _map_ch(self, ch: _Ch, fn_body: str, out_typ: types.Type, lines: list[str], prefix: str = "m") -> _Ch:
        """Combinator 3 (`map`): apply a pure Groovy expression over `_v` inside `ch`."""
        out = self._map_raw(ch.expr, "_v", fn_body, _Ctx(ch.rank, None), lines, prefix)
        return _Ch(out, out_typ, ch.rank, ch.guarded)

    def _pair_chs(self, chs: list[_Ch], lines: list[str], ctx: _Ctx) -> str:
        """Combinator 4 (`pair`): align `N` channels in `ctx` into one channel carrying `[_v0, ..., _vN-1]`."""
        acc = self._fresh("pr")
        if ctx.rank is Rank.RANK_0:
            if not chs:
                base = f"{ctx.active}.map {{ _t -> [] }}" if ctx.guarded else "Channel.value([])"
                lines.append(f"    {acc} = {base}")
                return acc
            base_expr = f"{ctx.active}.map {{ _t -> ['_a': []] }}" if ctx.guarded else "Channel.value(['_a': []])"
            chain = "".join(
                f"\n        .combine({rhs}).map {{ _m, _b -> ['_a': _m._a + [{val_e}]] }}"
                for rhs, val_e in (_combine_rhs(ch.expr, ch.typ) for ch in chs)
            )
            lines.append(f"    {acc} = {base_expr}{chain}\n        .map {{ _m -> _m._a }}")
            return acc
        assert ctx.active is not None
        chain = "".join(f"\n        .join({ch.expr}).map {{ _k, _a, _v -> [_k, _a + [_v]] }}" for ch in chs)
        lines.append(f"    {acc} = {ctx.active}.map {{ _k -> [_k, []] }}{chain}")
        return acc

    def _split_pred(
        self, pred: abt.Pred, env: Mapping[str, _Ch], lines: list[str], ctx: _Ctx
    ) -> tuple[_Ctx, _Ctx]:
        """Combinator 5 (`split` by predicate): partition `ctx` into `(hit_ctx, miss_ctx)`."""
        fvs = sorted(abt.free_vars_pred(pred))
        paired = self._pair_chs([self._lift(env[fv], lines, ctx) for fv in fvs], lines, ctx)
        p_expr = _render_pred_groovy(pred, {fv: f"_vals[{idx}]" for idx, fv in enumerate(fvs)})
        br = self._fresh("br")
        r0 = ctx.rank is Rank.RANK_0
        sig = "_vals" if r0 else "_k, _vals"
        ret = "true" if r0 else "_k"
        lines.extend([
            f"    {br} = {paired}.branch {{ {sig} ->",
            f"        hit: {p_expr}",
            f"            return {ret}",
            "        miss: true",
            f"            return {ret}",
            "    }",
        ])
        return _Ctx(ctx.rank, f"{br}.hit", ctx.list_keys), _Ctx(ctx.rank, f"{br}.miss", ctx.list_keys)

    def _merge(self, arm_chs: list[_Ch], out_typ: types.Type, lines: list[str], ctx: _Ctx) -> _Ch:
        """Combinator 6 (`merge`): disjoint union of branch outputs back into `ctx`."""
        assert arm_chs
        out = self._fresh("mrg")
        mix_tail = "".join(f".mix({c.expr})" for c in arm_chs[1:])
        first_tail = ".first()" if (ctx.rank is Rank.RANK_0 and not ctx.guarded) else ""
        lines.append(f"    {out} = {arm_chs[0].expr}{mix_tail}{first_tail}")
        return _Ch(out, out_typ, ctx.rank, ctx.guarded)

    def _scatter_gather(self, expr: abt.MapExpr, env: Mapping[str, _Ch], lines: list[str], ctx: _Ctx) -> _Ch:
        """Combinator 7 (`scatter` / `gather`): lower `MapExpr` from Rank 0 -> 1 or nested Rank 1 -> 1."""
        over_ch = self._lower_expr(expr.over, env, lines, ctx)
        assert isinstance(over_ch.typ, types.ListT)
        elem_t = over_ch.typ.elem
        nested_inside = _has_nested_map(expr.body)

        if ctx.rank is Rank.RANK_0:
            rows = self._fresh("sc")
            key_expr = "[_i as long]" if nested_inside else "(_i as long)"
            lines.append(
                f"    {rows} = {over_ch.expr}.flatMap {{ _xs -> "
                f"(0..<_xs.size()).collect {{ _i -> [{key_expr}, _xs[_i]] }} }}"
            )
            c_act = self._fresh("sact")
            lines.append(f"    {c_act} = {rows}.map {{ _k, _it -> _k }}")
            child_ctx = _Ctx(Rank.RANK_1, c_act, list_keys=nested_inside)
            body_ch = self._mat(expr.body, dict(env) | {expr.binder: _Ch(rows, elem_t, Rank.RANK_1)}, lines, child_ctx)
            cmp_expr = "_nf_cmp_cid(_a[0], _b[0])" if nested_inside else "(_a[0] <=> _b[0])"
            sorted_list = f"{body_ch.expr}.toList().map {{ _rs -> _rs.sort {{ _a, _b -> {cmp_expr} }}.collect {{ _r -> _r[1] }} }}"
            gathered = self._fresh("gth")
            if ctx.guarded:
                assert ctx.active is not None
                lines.append(
                    f"    {gathered} = {ctx.active}.combine({sorted_list}.map {{ _ys -> ['_v': _ys] }}).map {{ _t, _b -> _b._v }}"
                )
            else:
                lines.append(f"    {gathered} = {sorted_list}")
            return _Ch(gathered, types.ListT(body_ch.typ), Rank.RANK_0, ctx.guarded)

        assert ctx.list_keys
        fvs = sorted(abt.free_vars_expr(expr.body) - {expr.binder})
        fv_paired = self._pair_chs([self._lift(env[fv], lines, ctx) for fv in fvs], lines, ctx)
        mbr = self._fresh("mbr")
        lines.extend([
            f"    {mbr} = {over_ch.expr}.join({fv_paired}).branch {{ _k, _xs, _fvs ->",
            "        empty: _xs.isEmpty()",
            "        non_empty: true",
            "    }",
        ])
        rows = self._fresh("sc")
        lines.append(
            f"    {rows} = {mbr}.non_empty.flatMap {{ _k, _xs, _fvs -> "
            "(0..<_xs.size()).collect { _i -> [_k + [_i as long], _xs[_i], _fvs] } }"
        )
        c_act = self._fresh("sact")
        c_bind = self._fresh("sbind")
        lines.append(f"    {c_act} = {rows}.map {{ _ck, _it, _fvs -> _ck }}")
        lines.append(f"    {c_bind} = {rows}.map {{ _ck, _it, _fvs -> [_ck, _it] }}")
        child_ctx = _Ctx(Rank.RANK_1, c_act, list_keys=True)
        child_env = dict(env) | {expr.binder: _Ch(c_bind, elem_t, Rank.RANK_1)}
        for idx, fv in enumerate(fvs):
            fv_ch = self._fresh("sfv")
            lines.append(f"    {fv_ch} = {rows}.map {{ _ck, _it, _fvs -> [_ck, _fvs[{idx}]] }}")
            child_env[fv] = _Ch(fv_ch, env[fv].typ, Rank.RANK_1)
        body_ch = self._mat(expr.body, child_env, lines, child_ctx)
        gathered = self._fresh("gth")
        lines.append(
            f"    {gathered} = {body_ch.expr}"
            ".map { _ck, _y -> [_ck.take(_ck.size() - 1), [_ck.last(), _y]] }"
            ".groupTuple()"
            ".map { _k, _ps -> [_k, _ps.sort { _a, _b -> _a[0] <=> _b[0] }.collect { _r -> _r[1] }] }"
            f".mix({mbr}.empty.map {{ _k, _xs, _fvs -> [_k, []] }})"
        )
        return _Ch(gathered, types.ListT(body_ch.typ), Rank.RANK_1)

    # ------------------------------------------------------------------
    # Expression lowering (100% of Kernel ABT via the 7 combinators!)
    # ------------------------------------------------------------------

    def _lower_expr(self, expr: abt.Expr, env: Mapping[str, _Ch], lines: list[str], ctx: _Ctx) -> _Ch:
        match expr:
            case abt.Var(name):
                ch = env[name]
                if ch.rank == ctx.rank and ctx.rank is Rank.RANK_0 and (not ctx.guarded or ch.guarded):
                    return ch
                return self._lift(ch, lines, ctx)
            case abt.Lit(val, of):
                lt = of if of is not None else abt.runtime_val_type(val)
                return self._const(val_groovy(val, lt), lt, ctx)
            case abt.WidenExpr(inner, to_t):
                ich = self._lower_expr(inner, env, lines, ctx)
                return _Ch(ich.expr, to_t, ich.rank, ich.guarded, ich.ports)
            case abt.BoxExpr(inner):
                ich = self._mat(inner, env, lines, ctx)
                ts = g_lit(type_spec(ich.typ))
                return self._map_ch(ich, f"['__kind__': 'Dyn', 'spec': {ts}, '__val__': _v]", types.ANY, lines, "box")
            case abt.UnboxExpr(inner, to_t):
                ich = self._mat(inner, env, lines, ctx)
                return self._map_ch(ich, f"_nf_unbox(_v, {g_lit(type_spec(to_t))})", to_t, lines, "unbox")
            case abt.FieldExpr(target, fld):
                tch = self._lower_expr(target, env, lines, ctx)
                assert isinstance(tch.typ, types.RecordT)
                ft = tch.typ.fields[fld]
                if tch.ports is not None and fld in tch.ports:
                    port_ch = _Ch(tch.ports[fld], ft, tch.rank, tch.guarded)
                    if tch.rank == ctx.rank and (not ctx.guarded or tch.guarded):
                        return port_ch
                    return self._lift(port_ch, lines, ctx)
                return self._map_ch(self._materialize(tch, lines, ctx), f"_v[{g_str(fld)}]", ft, lines, "fld")
            case abt.InjExpr(lbl, payload, as_t):
                pch = self._mat(payload, env, lines, ctx)
                return self._map_ch(pch, f"['__tag__': {g_str(lbl)}, '__val__': _v]", as_t, lines, "inj")
            case abt.RecordExpr(f_exprs):
                if not f_exprs:
                    return self._const("[:]", types.RecordT({}), ctx)
                f_chs = [self._mat(fe, env, lines, ctx) for _, fe in f_exprs]
                ft_map = {fn: fc.typ for (fn, _), fc in zip(f_exprs, f_chs, strict=True)}
                paired = self._pair_chs(f_chs, lines, ctx)
                body = ", ".join(f"{g_str(fn)}: _a[{i}]" for i, (fn, _) in enumerate(f_exprs))
                return _Ch(self._map_raw(paired, "_a", f"[{body}]", ctx, lines, "rec"), types.RecordT(ft_map), ctx.rank, ctx.guarded)
            case abt.ListExpr(items, elem_t):
                if not items:
                    return self._const("[]", types.ListT(elem_t), ctx)
                return _Ch(self._pair_chs([self._mat(ie, env, lines, ctx) for ie in items], lines, ctx), types.ListT(elem_t), ctx.rank, ctx.guarded)
            case abt.AfterExpr(deps, body):
                paired = self._pair_chs([self._lift(env[d], lines, ctx) for d in deps], lines, ctx)
                act = self._fresh("aft")
                r0 = ctx.rank is Rank.RANK_0
                lines.append(f"    {act} = {paired}.map {{ {'_a -> true' if r0 else '_k, _a -> _k'} }}")
                sub_ctx = _Ctx(ctx.rank, act, ctx.list_keys)
                res = self._mat(body, env, lines, sub_ctx)
                if r0 and not ctx.guarded:
                    out = self._fresh("aftv")
                    lines.append(f"    {out} = {res.expr}.first()")
                    return _Ch(out, res.typ, Rank.RANK_0, guarded=False)
                return res
            case abt.GuardExpr(pred, body):
                hit_ctx, miss_ctx = self._split_pred(pred, env, lines, ctx)
                bch = self._mat(body, env, lines, hit_ctx)
                opt_t = types.opt_t(bch.typ)
                some_ch = self._map_ch(bch, "['__tag__': 'Some', '__val__': _v]", opt_t, lines, "some")
                null_ch = self._const("['__tag__': 'Null', '__val__': [:]]", opt_t, miss_ctx)
                return self._merge([some_ch, null_ch], opt_t, lines, ctx)
            case abt.CaseExpr(scrut, arms):
                sch = self._mat(scrut, env, lines, ctx)
                assert isinstance(sch.typ, types.SumT)
                br = self._fresh("case")
                r0 = ctx.rank is Rank.RANK_0
                arm_bnames: dict[str, str] = {}
                used_bnames: set[str] = set()
                lines.append(f"    {br} = {sch.expr}.branch {{ {'_sv' if r0 else '_k, _sv'} ->")
                for arm in arms:
                    bn = alloc_ident(f"arm_{arm.label}", used_bnames, prefix="arm")
                    arm_bnames[arm.label] = bn
                    lines.append(f"        {bn}: _sv.__tag__ == {g_str(arm.label)}")
                    lines.append(f"            return {'_sv.__val__' if r0 else '[_k, _sv.__val__]'}")
                lines.append("    }")
                arm_outs: list[_Ch] = []
                for arm in arms:
                    bn = arm_bnames[arm.label]
                    aact = self._fresh("cact")
                    lines.append(f"    {aact} = {br}.{bn}.map {{ {'_v -> true' if r0 else '_k, _v -> _k'} }}")
                    arm_ctx = _Ctx(ctx.rank, aact, ctx.list_keys)
                    arm_env = dict(env) | {arm.binder: _Ch(f"{br}.{bn}", sch.typ.arms[arm.label], ctx.rank, guarded=r0)}
                    arm_outs.append(self._mat(arm.body, arm_env, lines, arm_ctx))
                return self._merge(arm_outs, arm_outs[-1].typ, lines, ctx)
            case abt.ChooseExpr(branches, default):
                rem_ctx = ctx
                br_outs: list[_Ch] = []
                for branch in branches:
                    hit_ctx, rem_ctx = self._split_pred(branch.pred, env, lines, rem_ctx)
                    br_outs.append(self._mat(branch.body, env, lines, hit_ctx))
                br_outs.append(self._mat(default, env, lines, rem_ctx))
                return self._merge(br_outs, br_outs[0].typ, lines, ctx)
            case abt.TolerateExpr(codes, body):
                match body:
                    case abt.CallExpr(abt.ExecTask() | abt.ScriptTask() as target, args):
                        return self._lower_native_call(target, args, codes, env, lines, ctx)
                    case abt.CallExpr(abt.CodeTask() as target, args):
                        return self._lower_native_call(lower_code_task(target), args, codes, env, lines, ctx)
                    case _:
                        raise AssertionError(f"Unsupported tolerated body: {body!r}")
            case abt.CallExpr(target, args):
                match target:
                    case abt.Workflow():
                        return self._lower_subwf_call(target, args, env, lines, ctx)
                    case abt.OpaqueTask():
                        return self._lower_opaque_call(target, args, env, lines, ctx)
                    case abt.CodeTask():
                        return self._lower_native_call(lower_code_task(target), args, frozenset(), env, lines, ctx)
                    case abt.ExecTask() | abt.ScriptTask():
                        return self._lower_native_call(target, args, frozenset(), env, lines, ctx)
                    case _:
                        assert_never(target)
            case abt.MapExpr():
                return self._scatter_gather(expr, env, lines, ctx)
            case abt.FlattenExpr(inner):
                ich = self._mat(inner, env, lines, ctx)
                assert isinstance(ich.typ, types.ListT) and isinstance(ich.typ.elem, types.ListT)
                return self._map_ch(ich, "_v.collectMany { _sub -> _sub }", ich.typ.elem, lines, "flat")
            case abt.ZipExpr(lists) | abt.ProductExpr(lists):
                is_zip = isinstance(expr, abt.ZipExpr)
                lchs = [self._mat(le, env, lines, ctx) for le in lists]
                elem_fields: dict[str, types.Type] = {}
                for idx, lc in enumerate(lchs):
                    assert isinstance(lc.typ, types.ListT)
                    elem_fields[f"_{idx}"] = lc.typ.elem
                fn = "_nf_zip" if is_zip else "_nf_product"
                pfx = "zip" if is_zip else "prod"
                out = self._map_raw(self._pair_chs(lchs, lines, ctx), "_seqs", f"{fn}(_seqs)", ctx, lines, pfx)
                return _Ch(out, types.ListT(types.RecordT(elem_fields)), ctx.rank, ctx.guarded)
            case abt.GroupByExpr(inner, key):
                ich = self._mat(inner, env, lines, ctx)
                assert isinstance(ich.typ, types.ListT) and isinstance(ich.typ.elem, types.RecordT)
                grp_t = types.ListT(types.RecordT({"items": ich.typ, "key": ich.typ.elem.fields[key]}))
                return self._map_ch(ich, f"_nf_group_by(_v, {g_str(key)})", grp_t, lines, "grp")
            case abt.JoinExpr(left, right, lk, rk):
                lch = self._mat(left, env, lines, ctx)
                rch = self._mat(right, env, lines, ctx)
                assert isinstance(lch.typ, types.ListT) and isinstance(lch.typ.elem, types.RecordT)
                assert isinstance(rch.typ, types.ListT) and isinstance(rch.typ.elem, types.RecordT)
                out = self._map_raw(
                    self._pair_chs([lch, rch], lines, ctx),
                    "_a",
                    f"_nf_join_recs(_a[0], _a[1], {g_str(lk)}, {g_str(rk)})",
                    ctx,
                    lines,
                    "jn",
                )
                jn_rec = types.RecordT({"key": lch.typ.elem.fields[lk], "left": lch.typ.elem, "right": rch.typ.elem})
                return _Ch(out, types.ListT(jn_rec), ctx.rank, ctx.guarded)
            case abt.LoopExpr():
                raise AssertionError("LoopExpr rejected in Stage 3 audit")
            case _:
                assert_never(expr)

    # ------------------------------------------------------------------
    # Leaf Call Lowering (Layer 1 Native, Opaque, Subworkflow)
    # ------------------------------------------------------------------

    def _lower_native_call(
        self,
        target: abt.ExecTask | abt.ScriptTask,
        args: tuple[tuple[str, abt.Expr], ...],
        tol_codes: frozenset[int],
        env: Mapping[str, _Ch],
        lines: list[str],
        ctx: _Ctx,
    ) -> _Ch:
        comp_ports = frozenset(name for name, arg_e in args if _expr_may_carry_companions(arg_e, env))
        plan = self.l1.emit_task(
            target,
            tol_codes,
            rank=ctx.rank,
            step_label=self._cur_step_label,
            extra_labels=self._cur_labels,
            guarded_zero_in=ctx.guarded,
            comp_ports=comp_ports,
        )
        arg_map = dict(args)
        arg_chs = [self._mat(arg_map[ps.name], env, lines, ctx) for ps in plan.input_ports]
        r0 = ctx.rank is Rank.RANK_0
        if r0:
            call_args: list[str] = []
            for ps, ach in zip(plan.input_ports, arg_chs, strict=True):
                if ps.kind is PortKind.VAL:
                    call_args.append(ach.expr)
                else:
                    call_args.extend(f"{ach.expr}.map {{ _p -> {expr} }}" for expr in _stage_port_exprs(ps.kind, "_p"))
            if plan.guarded_trigger:
                assert ctx.active is not None
                call_args.append(ctx.active)
            lines.append(f"    {plan.name}({', '.join(call_args)})")
            zero_in_unguarded = len(call_args) == 0 and not ctx.guarded
        else:
            paired = self._pair_chs(arg_chs, lines, ctx)
            tup_items = ["_k"]
            for idx, ps in enumerate(plan.input_ports):
                tup_items.extend(_stage_port_exprs(ps.kind, f"_a[{idx}]"))
            in_ch = self._fresh("tin")
            lines.append(f"    {in_ch} = {paired}.map {{ _k, _a -> tuple({', '.join(tup_items)}) }}")
            lines.append(f"    {plan.name}({in_ch})")
            zero_in_unguarded = False

        def _opt_wrap(
            raw_e: str, present_e: str, absent_e: str, *, box: bool = False, check_single: bool = False
        ) -> str:
            guard = "if( _v instanceof List ) error('CaptureFailed: ambiguous Opt glob'); " if check_single else ""
            if r0:
                base = f"{raw_e}.map {{ _v -> {guard}{present_e} }}.ifEmpty {{ {absent_e} }}"
                if not ctx.guarded:
                    return base
                assert ctx.active is not None
                if box:
                    return f"{ctx.active}.combine({base}.map {{ _x -> ['_v': _x] }}).map {{ _t, _b -> _b._v }}"
                return f"{ctx.active}.combine({base}).map {{ _t, _v -> _v }}"
            return (
                f"{plan.name}.out._k_done.map {{ _k -> [_k, true] }}.join({raw_e}, remainder: true)"
                f".map {{ _k, _d, _v -> {guard}[_k, _v == null ? ({absent_e}) : ({present_e})] }}"
            )

        is_tol = bool(plan.tol_codes)
        port_map: dict[str, str] = {}
        for ospec in plan.outputs:
            raw = f"{plan.name}.out.{ospec.emit_name}"
            if ospec.is_text:
                if ospec.typ == types.STRING:
                    read_e = "_nf_text(_v)"
                    read_p = "_nf_text(_p)"
                else:
                    spec_g = g_lit(type_spec(ospec.typ))
                    read_e = f"_nf_read(_v, {spec_g})"
                    read_p = f"_nf_read(_p, {spec_g})"
                ch_e = (
                    _opt_wrap(raw, read_e, "'__ABS__'")
                    if is_tol
                    else f"{raw}.map {{ {'_p -> ' + read_p if r0 else '_k, _p -> [_k, ' + read_p + ']'} }}"
                )
            elif ospec.is_list:
                ch_e = _opt_wrap(raw, "_nf_sort_paths(_v)", "[]", box=True)
            elif ospec.is_opt:
                ch_e = _opt_wrap(
                    raw, "['__tag__': 'Some', '__val__': _v]", "['__tag__': 'Null', '__val__': [:]]", check_single=True
                )
            elif ospec.comp_emits:
                assert isinstance(ospec.typ, types.FileT)
                raw_chs = [raw, *(f"{plan.name}.out.{ce}" for _, ce in ospec.comp_emits)]
                c_chs = [
                    _Ch(_opt_wrap(rc, "_v", "'__ABS__'") if is_tol else rc, types.FileT(), ctx.rank, ctx.guarded)
                    for rc in raw_chs
                ]
                comp_items = [f"[{g_str(sfx)}, _c[{i + 1}]]" for i, (sfx, _) in enumerate(ospec.comp_emits)]
                wrap_e = f"_nf_wrap_comp(_c[0], [{', '.join(comp_items)}], {g_lit(ospec.typ.default_fmt)}, {g_lit(ospec.typ.enc)})"
                if is_tol:
                    wrap_e = f"(_c[0] == '__ABS__' ? '__ABS__' : {wrap_e})"
                ch_e = self._map_raw(self._pair_chs(c_chs, lines, ctx), "_c", wrap_e, ctx, lines, "cmp")
            else:
                ch_e = _opt_wrap(raw, "_v", "'__ABS__'") if is_tol else raw
            port_map[ospec.name] = f"{ch_e}.first()" if (zero_in_unguarded and not is_tol) else ch_e

        rec_t = types.RecordT({o.name: o.typ for o in target.outputs})
        if is_tol:
            tol_present = (
                f"{{ println('sophios-tolerated ' + groovy.json.JsonOutput.toJson("
                f"[step: {g_str(plan.name)}, exit_code: _v.text.trim().toInteger()])); return true }}()"
            )
            tol_e = _opt_wrap(f"{plan.name}.out._tol", tol_present, "false")
            tol_chs = [_Ch(tol_e, types.BOOL, ctx.rank, ctx.guarded)] + [
                _Ch(port_map[o.name], o.typ, ctx.rank, ctx.guarded) for o in target.outputs
            ]
            rec_items = ", ".join(f"{g_str(o.name)}: _a[{i + 1}]" for i, o in enumerate(target.outputs))
            rec_lit = f"[{rec_items}]" if rec_items else "[:]"
            is_text_out = {ospec.name for ospec in plan.outputs if ospec.is_text}
            req_checks = [
                f"if( _a[{i + 1}] == '__ABS__' ) error('CaptureFailed: missing output {o.name}');"
                for i, o in enumerate(target.outputs)
                if o.name in is_text_out or (not types.is_opt(o.typ) and not isinstance(o.typ, types.ListT))
            ]
            if req_checks:
                chk = " ".join(req_checks)
                out_e = f"_a[0] ? ['__tag__': 'Null', '__val__': [:]] : ({{ {chk} return ['__tag__': 'Some', '__val__': {rec_lit}] }}())"
            else:
                out_e = f"_a[0] ? ['__tag__': 'Null', '__val__': [:]] : ['__tag__': 'Some', '__val__': {rec_lit}]"
            out_ch = self._map_raw(self._pair_chs(tol_chs, lines, ctx), "_a", out_e, ctx, lines, "tol")
            if r0 and not ctx.guarded:
                out_v = self._fresh("tolv")
                lines.append(f"    {out_v} = {out_ch}.first()")
                out_ch = out_v
            return _Ch(out_ch, types.opt_t(rec_t), ctx.rank, ctx.guarded)

        if not port_map:
            done_e = f"{plan.name}.out._k_done.map {{ {'_d -> [:]' if r0 else '_k -> [_k, [:]]'} }}"
            return _Ch(f"{done_e}.first()" if zero_in_unguarded else done_e, rec_t, ctx.rank, ctx.guarded, {})
        return _Ch("", rec_t, ctx.rank, ctx.guarded, port_map)

    def _lower_opaque_call(
        self,
        target: abt.OpaqueTask,
        args: tuple[tuple[str, abt.Expr], ...],
        env: Mapping[str, _Ch],
        lines: list[str],
        ctx: _Ctx,
    ) -> _Ch:
        pname = self.l1.emit_opaque(target, step_label=self._cur_step_label, extra_labels=self._cur_labels)
        payload = target.payload if isinstance(target.payload, Mapping) else {}
        arg_map = dict(args)
        paired = self._pair_chs([self._mat(arg_map[inp.name], env, lines, ctx) for inp in target.inputs], lines, ctx)
        m_items = ", ".join(f"{g_str(inp.name)}: _a[{idx}]" for idx, inp in enumerate(target.inputs))
        m_lit = f"[{m_items}]" if m_items else "[:]"
        sync_ch = self._fresh("opsync")
        cids_ch = self._fresh("opcids")
        if ctx.rank is Rank.RANK_0:
            row_map = f"_a -> [[0L], {m_lit}]"
            sort_tail = ""
        else:
            row_map = f"_k, _a -> [_k, {m_lit}]"
            cmp_e = "_nf_cmp_cid(_a[0], _b[0])" if ctx.list_keys else "(_a[0] <=> _b[0])"
            sort_tail = f".sort {{ _a, _b -> {cmp_e} }}"
        lines.append(f"    {sync_ch} = {paired}.map {{ {row_map} }}.toList().map {{ _rs -> ['v': _rs{sort_tail}] }}")
        lines.append(f"    {cids_ch} = {sync_ch}.map {{ _box -> ['v': _box.v.collect {{ _r -> _r[0] }}] }}")

        raw_in_abi = payload.get("in_abi")
        if isinstance(raw_in_abi, (list, tuple)):
            in_abi: list[dict[str, Any]] = [dict(x) for x in raw_in_abi]
        else:
            in_abi = [
                {
                    "k": (
                        "path"
                        if isinstance(p.typ, (types.FileT, types.DirT))
                        or (isinstance(p.typ, types.ListT) and isinstance(p.typ.elem, (types.FileT, types.DirT)))
                        else "val"
                    ),
                    "port": p.name,
                }
                for p in target.inputs
            ]
        call_chs: list[str] = []
        for c_abi in in_abi:
            och = self._fresh("opch")
            lines.append(
                f"    {och} = {sync_ch}.flatMap {{ _box -> _box.v.collect {{ _r -> _nf_to_opaque(_r[1], {g_lit(c_abi)}) }} }}"
            )
            call_chs.append(och)
        lines.append(f"    {pname}({', '.join(call_chs)})")

        unnamed_outs = frozenset(payload.get("unnamed_outputs", ()))
        raw_out_abi = payload.get("out_abi")
        total_nf_outs = int(payload.get("total_nf_outputs", len(target.outputs)))
        if isinstance(raw_out_abi, (list, tuple)):
            out_abis: list[dict[str, Any]] = [dict(x) for x in raw_out_abi]
        else:
            out_abis = [
                {
                    "k": "auto",
                    "emit": None if (o.name in unnamed_outs or not is_valid_nf_output_name(o.name)) else o.name,
                    "idx": idx,
                    "optional": False,
                }
                for idx, o in enumerate(target.outputs)
            ]

        port_map: dict[str, str] = {}
        for out_idx, (out, o_abi) in enumerate(zip(target.outputs, out_abis, strict=False)):
            emit_name = o_abi.get("emit")
            pos_idx = int(o_abi.get("idx", out_idx))
            if isinstance(emit_name, str) and is_valid_nf_output_name(emit_name):
                raw_ref = f"{pname}.out.{emit_name}"
            else:
                raw_ref = f"{pname}.out" if total_nf_outs == 1 else f"{pname}.out[{pos_idx}]"
            conv = self._fresh("opcv")
            pair_expr = (
                f"{cids_ch}.combine({raw_ref}.toList().map {{ _xs -> ['v': _xs] }}).flatMap {{ _cb, _ob -> "
                f"_nf_pair_opaque_out(_cb.v, _ob.v, {g_lit(o_abi)}, {g_lit(type_spec(out.typ))}) }}"
            )
            if ctx.rank is Rank.RANK_0:
                tail = "" if ctx.guarded else ".first()"
                lines.append(f"    {conv} = {pair_expr}.map {{ _k, _v -> _v }}{tail}")
            else:
                lines.append(f"    {conv} = {pair_expr}")
            port_map[out.name] = conv

        rec_t = types.RecordT({o.name: o.typ for o in target.outputs})
        return _Ch("", rec_t, ctx.rank, ctx.guarded, port_map) if port_map else self._const("[:]", rec_t, ctx)

    def _lower_bindings(
        self, bindings: tuple[abt.Binding, ...], env: dict[str, _Ch], lines: list[str], ctx: _Ctx
    ) -> None:
        for b in bindings:
            prev_label = self._cur_step_label
            prev_labels = self._cur_labels
            self._cur_step_label = f"{prev_label}~{b.meta.step_id}" if prev_label else b.meta.step_id
            self._cur_labels = prev_labels | b.meta.labels
            env[b.var] = self._lower_expr(b.expr, env, lines, ctx)
            self._cur_step_label = prev_label
            self._cur_labels = prev_labels

    def _emit_subworkflow(self, wf: abt.Workflow, ctx_proto: _Ctx) -> tuple[str, dict[str, str], Mapping[str, types.Type]]:
        self._wf_seq += 1
        wf_ident = f"SUB_{sanitize_ident(wf.name).upper()}_{self._wf_seq}"
        checked = statics.check_workflow(wf)
        assert checked.ok
        take_lines: list[str] = []
        used_vars: set[str] = {"_ch_act"}
        env: dict[str, _Ch] = {}
        need_act = ctx_proto.rank is Rank.RANK_1 or ctx_proto.guarded
        if need_act:
            take_lines.append("    _ch_act")
        sub_ctx = _Ctx(ctx_proto.rank, "_ch_act" if need_act else None, ctx_proto.list_keys)
        for inp in wf.inputs:
            iv = alloc_ident(inp.name, used_vars, prefix="in")
            take_lines.append(f"    {iv}")
            env[inp.name] = _Ch(iv, inp.typ, sub_ctx.rank, sub_ctx.guarded)
        body_lines: list[str] = []
        self._lower_bindings(wf.bindings, env, body_lines, sub_ctx)

        emit_map: dict[str, str] = {}
        used_emits: set[str] = set()
        emit_lines: list[str] = []
        for oname, oexpr in wf.outputs:
            ename = alloc_ident(oname, used_emits, prefix="out")
            emit_map[oname] = ename
            emit_lines.append(f"    {ename} = {self._mat(oexpr, env, body_lines, sub_ctx).expr}")

        wf_lines = [f"workflow {wf_ident} {{"]
        if take_lines:
            wf_lines.extend(["    take:", *take_lines])
        wf_lines.extend(["    main:", *body_lines])
        if emit_lines:
            wf_lines.extend(["    emit:", *emit_lines])
        wf_lines.append("}")
        self._wf_blocks.append("\n".join(wf_lines))
        return wf_ident, emit_map, checked.output_types

    def _lower_subwf_call(
        self, target: abt.Workflow, args: tuple[tuple[str, abt.Expr], ...], env: Mapping[str, _Ch], lines: list[str], ctx: _Ctx
    ) -> _Ch:
        sub_name, emit_map, output_types = self._emit_subworkflow(target, ctx)
        arg_map = dict(args)
        call_args: list[str] = []
        if ctx.rank is Rank.RANK_1 or ctx.guarded:
            assert ctx.active is not None
            call_args.append(ctx.active)
        call_args.extend(self._mat(arg_map[inp.name], env, lines, ctx).expr for inp in target.inputs)
        lines.append(f"    {sub_name}({', '.join(call_args)})")
        rec_t = types.RecordT(output_types)
        port_map = {oname: f"{sub_name}.out.{ename}" for oname, ename in emit_map.items()}
        return _Ch("", rec_t, ctx.rank, ctx.guarded, port_map) if port_map else self._const("[:]", rec_t, ctx)

    # ------------------------------------------------------------------
    # Top-level script rendering
    # ------------------------------------------------------------------

    def render_script(self, wf: abt.Workflow) -> str:
        """Render a complete Nextflow DSL2 `workflow.nf` (and optional `_sophios_runtime.nf`)."""
        checked = statics.check_workflow(wf)
        assert checked.ok
        root_ctx = _Ctx(Rank.RANK_0, active=None, list_keys=False)
        writable_inputs = find_service_output_folders(wf)
        used_vars: set[str] = set()
        entry_lines = [
            "workflow {",
            "    main:",
            "    if( !nextflow.NF.isSyntaxParserV2() )",
            f"        error {g_str(NF_PARSER_MSG)}",
        ]
        env: dict[str, _Ch] = {}
        for inp in wf.inputs:
            v = alloc_ident(inp.name, used_vars, prefix="in")
            fallback = (
                val_groovy(inp.default, inp.typ)
                if inp.default is not None
                else f"error({g_str('Missing required workflow parameter: ' + inp.name)})"
            )
            val_expr = (
                f"_nf_has_param(params, {g_str(inp.name)}) ? "
                f"_nf_in(_nf_get_param(params, {g_str(inp.name)}), {g_lit(type_spec(inp.typ))}) : {fallback}"
            )
            if (
                isinstance(inp.typ, (types.FileT, types.DirT))
                and not (isinstance(inp.typ, types.FileT) and inp.typ.companions)
                and inp.name not in writable_inputs
            ):
                val_expr = f"_nf_require_path({val_expr})"
            entry_lines.append(f"    {v} = Channel.value({val_expr})")
            env[inp.name] = _Ch(v, inp.typ, Rank.RANK_0, guarded=False)

        self._lower_bindings(wf.bindings, env, entry_lines, root_ctx)

        out_chs = [self._mat(oexpr, env, entry_lines, root_ctx) for _, oexpr in wf.outputs]
        out_names = [oname for oname, _ in wf.outputs]
        out_rec_t = types.RecordT(checked.output_types)
        if not out_chs:
            entry_lines.append("    _sophios_wire = Channel.value([:])")
        else:
            paired = self._pair_chs(out_chs, entry_lines, root_ctx)
            rec_lit = "[" + ", ".join(f"{g_str(on)}: _a[{i}]" for i, on in enumerate(out_names)) + "]"
            if any(_needs_wire_helper(checked.output_types[on]) for on in out_names):
                svc_lit = "true" if self._service else "false"
                rep_lit = "false" if self._service else "true"
                entry_lines.append(
                    f"    _sophios_wire = {paired}.map {{ _a -> "
                    f"_nf_wire_record({rec_lit}, {g_lit(type_spec(out_rec_t))}, workflow.outputDir, {svc_lit}, {rep_lit}) }}"
                )
            else:
                entry_lines.append(f"    _sophios_wire = {paired}.map {{ _a -> {rec_lit} }}")

        if self._record:
            entry_lines.extend([
                "    _sophios_wire.toList().subscribe { _wlist ->",
                "        if( _wlist.isEmpty() )",
                "            error('Sophios workflow produced no output record')",
                "        java.nio.file.Files.createDirectories(workflow.outputDir)",
                "        def _jsonTxt = groovy.json.JsonOutput.toJson(_wlist[0])",
                "        workflow.outputDir.resolve('_sophios_outputs.json').toFile().setText(_jsonTxt + '\\n', 'UTF-8')",
                "        println('sophios-output ' + _jsonTxt)",
                "    }",
            ])

        can_publish = bool(wf.outputs) and all(is_valid_nf_output_name(on) for on, _ in wf.outputs)
        if can_publish:
            entry_lines.extend(["", "    publish:"])
            for oname, _ in wf.outputs:
                entry_lines.append(
                    f"    {oname} = _sophios_wire.filter {{ _w -> _w[{g_str(oname)}] != null }}"
                    f".map {{ _w -> _w[{g_str(oname)}] }}"
                )
        entry_lines.append("}")

        raw_body = "\n\n".join([*self.l1.proc_blocks, *self.l1.wf_blocks, *self._wf_blocks, "\n".join(entry_lines)])
        includes = list(self.l1.include_lines)
        helpers, inc_line, mod_src = bundle_runtime_helpers(
            raw_body, inline_limit=None if self._service else _INLINE_HELPER_LINE_LIMIT
        )
        if inc_line and mod_src:
            includes.append(inc_line)
            self.l1.extra_files["_sophios_runtime.nf"] = mod_src

        sections = [
            "nextflow.enable.dsl=2",
            *(["\n".join(includes)] if includes else []),
            *([helpers] if helpers else []),
            raw_body,
        ]
        if can_publish:
            sections.append("output {\n" + "".join(f"    {oname} {{ }}\n" for oname, _ in wf.outputs) + "}")
        return "\n\n".join(sections) + "\n"
