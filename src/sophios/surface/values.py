"""Shared structural value coercion across `.wic` literals, Python constants, and runtime job inputs."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
import math
from typing import Any

from sophios import diagnostics
from sophios.kernel import abt, types
from . import syntax

__all__ = ["ValuePolicy", "coerce_value"]


@dataclass(frozen=True, slots=True)
class ValuePolicy:
    """Surface-specific leaf rules for `coerce_value`."""

    check_file: Callable[[Any, types.FileT], abt.Val | None]
    check_dir: Callable[[Any, types.DirT], abt.Val | None]
    check_enum: Callable[[Any, types.SumT], abt.Val | None]
    null_sentinel: object = None
    reject_none: str | None = None
    unit_accepts_null: bool = False
    any_accepts_null: bool = False
    int_to_float: bool = False
    allow_tuple: bool = True
    allow_mapping: bool = True
    allow_declared_sum: bool = True
    any_wraps_nested: bool = False
    on_mapping: Callable[[Mapping[Any, Any]], None] | None = None
    on_value: Callable[[Any], None] | None = None
    span: diagnostics.SourceSpan | None = None
    label: str = "Value"


def _add_err(
    diags: list[diagnostics.Diagnostic],
    msg: str,
    fix: str,
    span: diagnostics.SourceSpan | None,
) -> None:
    diags.append(syntax.diag_err(diagnostics.Code.E203, msg, fix, span))


def _coerce_any(raw: Any, policy: ValuePolicy, diags: list[diagnostics.Diagnostic]) -> abt.Val | None:
    if policy.on_mapping is not None and isinstance(raw, Mapping):
        policy.on_mapping(raw)
    if raw is policy.null_sentinel and policy.any_accepts_null:
        return abt.UNIT_VAL
    match raw:
        case bool():
            return abt.BoolVal(raw)
        case int():
            return abt.IntVal(raw)
        case float() if math.isfinite(raw):
            return abt.FloatVal(raw)
        case str():
            return abt.StringVal(raw)
        case list() | tuple() if policy.allow_tuple or isinstance(raw, list):
            start = len(diags)
            items: list[abt.Val] = []
            for item in raw:
                iv = _coerce_any(item, policy, diags)
                if iv is not None:
                    items.append(abt.DynVal(iv) if policy.any_wraps_nested else iv)
            return abt.ListVal(tuple(items)) if len(diags) == start else None
        case Mapping() if policy.allow_mapping or isinstance(raw, dict):
            start = len(diags)
            pairs: list[tuple[str, abt.Val]] = []
            for key, rv in raw.items():
                if not isinstance(key, str):
                    _add_err(diags, f"Map key must be String, got {key!r}", "Use string keys.", policy.span)
                elif (iv := _coerce_any(rv, policy, diags)) is not None:
                    pairs.append((key, abt.DynVal(iv) if policy.any_wraps_nested else iv))
            return abt.MapVal(tuple(pairs)) if len(diags) == start else None
        case _:
            _add_err(diags, f"Unsupported Any value {raw!r}", "Use a scalar, list, or string-keyed map.", policy.span)
            return None


def _as_record_mapping(raw: Any, null_sentinel: object) -> Mapping[Any, Any] | None:
    if is_dataclass(raw) and not isinstance(raw, type):
        return {f.name: (null_sentinel if (v := getattr(raw, f.name)) is None else v) for f in fields(raw)}
    if isinstance(raw, tuple) and hasattr(raw, "_fields"):
        return {fn: (null_sentinel if (v := getattr(raw, fn)) is None else v) for fn in raw._fields}
    return None


def coerce_value(
    raw: Any,
    expected: types.Type,
    policy: ValuePolicy,
    diags: list[diagnostics.Diagnostic],
) -> abt.Val | None:
    """Validate and convert `raw` against `expected` under `policy`, appending E203 diagnostics on mismatch."""
    if policy.reject_none is not None and raw is None:
        _add_err(diags, policy.reject_none, "Omit the argument or pass `types.Null`.", policy.span)
        return None
    if policy.on_mapping is not None and isinstance(raw, Mapping):
        policy.on_mapping(raw)

    if (opt_inner := types.opt_elem(expected)) is not None:
        if raw is policy.null_sentinel:
            return abt.InjVal("Null", abt.UNIT_VAL)
        inner = coerce_value(raw, opt_inner, policy, diags)
        return abt.InjVal("Some", inner) if inner is not None else None

    if raw is policy.null_sentinel and not (
        policy.unit_accepts_null and (expected == types.UNIT or isinstance(expected, types.AnyT))
    ):
        _add_err(diags, f"{policy.label} does not accept null for {expected}",
                 "Use an Opt(...) type or pass a non-null value.", policy.span)
        return None

    match expected:
        case types.FileT():
            if (fv := policy.check_file(raw, expected)) is not None:
                return fv
            _add_err(diags, f"{policy.label} expects {expected}, got {type(raw).__name__}",
                     "Provide a valid File value.", policy.span)
            return None
        case types.DirT():
            if (dv := policy.check_dir(raw, expected)) is not None:
                return dv
            _add_err(diags, f"{policy.label} expects {expected}, got {type(raw).__name__}",
                     "Provide a valid Dir value.", policy.span)
            return None
        case types.SumT() if types.is_enum(expected):
            if (ev := policy.check_enum(raw, expected)) is not None:
                return ev
            _add_err(diags, f"{policy.label} expects one of {list(expected.arms)}, got {raw!r}",
                     f"Use one of: {', '.join(expected.arms)}.", policy.span)
            return None

    if policy.on_value is not None:
        policy.on_value(raw)

    is_map = isinstance(raw, Mapping) and (policy.allow_mapping or isinstance(raw, dict))
    match expected:
        case types.AnyT():
            inner_any = _coerce_any(raw, policy, diags)
            return abt.DynVal(inner_any) if inner_any is not None else None
        case types.SumT() if syntax.is_union_sum(expected):
            def _probe(item: Any, arm: types.Type) -> abt.Val | None:
                probe_diags: list[diagnostics.Diagnostic] = []
                try:
                    val = coerce_value(item, arm, policy, probe_diags)
                except diagnostics.SophiosError:
                    return None
                return None if probe_diags else val

            picked: tuple[str, abt.Val] | diagnostics.Diagnostic = syntax.union_arm(raw, expected, _probe, policy.span)
            if isinstance(picked, diagnostics.Diagnostic):
                diags.append(picked)
                return None
            return abt.InjVal(picked[0], picked[1])
        case types.SumT() if policy.allow_declared_sum:
            if is_map and len(raw) == 1:
                tag, payload = next(iter(raw.items()))
                if isinstance(tag, str) and tag in expected.arms:
                    pv = coerce_value(payload, expected.arms[tag], policy, diags)
                    return abt.InjVal(tag, pv) if pv is not None else None
            _add_err(diags, f"{policy.label} expects `{{tag: payload}}` for {expected}",
                     f"Use one of labels: {', '.join(expected.arms)}.", policy.span)
            return None
        case types.BoolT() if isinstance(raw, bool):
            return abt.BoolVal(raw)
        case types.IntT() if isinstance(raw, int) and not isinstance(raw, bool):
            return abt.IntVal(raw)
        case types.FloatT() if not isinstance(raw, bool):
            if isinstance(raw, float) and math.isfinite(raw):
                return abt.FloatVal(raw)
            if policy.int_to_float and isinstance(raw, int) and math.isfinite(float(raw)):
                return abt.FloatVal(float(raw))
        case types.StringT() if isinstance(raw, str):
            return abt.StringVal(raw)
        case types.RecordT(()) if raw == {} or (policy.unit_accepts_null and raw is policy.null_sentinel):
            return abt.UNIT_VAL
        case types.ListT(elem) if isinstance(raw, (list, tuple)) and (policy.allow_tuple or isinstance(raw, list)):
            start = len(diags)
            vs = [v for it in raw if (v := coerce_value(it, elem, policy, diags)) is not None]
            return abt.ListVal(tuple(vs)) if len(diags) == start else None
        case types.MapT(val_t) if is_map:
            start = len(diags)
            mp: list[tuple[str, abt.Val]] = []
            for k, rv in raw.items():
                if not isinstance(k, str):
                    _add_err(diags, f"Map key must be String, got {k!r}", "Use string keys.", policy.span)
                elif (v := coerce_value(rv, val_t, policy, diags)) is not None:
                    mp.append((k, v))
            return abt.MapVal(tuple(mp)) if len(diags) == start else None
        case types.RecordT(items) if is_map or (rec := _as_record_mapping(raw, policy.null_sentinel)) is not None:
            rec_map = raw if is_map else rec
            assert rec_map is not None
            start = len(diags)
            expected_keys = set(expected.fields)
            for extra_k in rec_map:
                if extra_k not in expected_keys:
                    _add_err(diags, f"Unexpected record field {extra_k!r}",
                             f"Allowed: {sorted(expected_keys)}.", policy.span)
            rp: list[tuple[str, abt.Val]] = []
            for fn, ft in items:
                if fn not in rec_map:
                    _add_err(diags, f"Missing record field {fn!r}", f"Provide field `{fn}`.", policy.span)
                elif (fv := coerce_value(rec_map[fn], ft, policy, diags)) is not None:
                    rp.append((fn, fv))
            return abt.RecordVal(tuple(rp)) if len(diags) == start else None

    _add_err(diags, f"{policy.label} does not match {expected}", "Match expected type.", policy.span)
    return None
