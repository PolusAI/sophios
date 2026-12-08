"""Stage 2a coercion elaboration, bidirectional YAML literals, and StaticError mapping (§3.2, §7)."""
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
import math
from typing import Any, Literal, assert_never, cast
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from . import syntax
from .schema import (
    ChooseElseDict,
    ChooseWhenDict,
    MapDict,
    NeedsDict,
    StageInputDict,
    StepDict,
    ToolDict,
    ToolWicDoc,
    WorkflowDict,
    WorkflowWicDoc,
)


def _err(
    diags: list[diagnostics.Diagnostic],
    code: diagnostics.Code,
    msg: str,
    fix: str,
    span: diagnostics.SourceSpan | None = None,
) -> None:
    diags.append(syntax.diag_err(code, msg, fix, span))


def static_error_to_diagnostic(err: statics.StaticError) -> diagnostics.Diagnostic:
    """Map a pure Kernel StaticError 6-for-6 to its Stage 2 Diagnostic (E201-E206)."""
    span = err.origin if isinstance(err.origin, diagnostics.SourceSpan) else None
    match err:
        case statics.UnboundName(name):
            return syntax.diag_err(diagnostics.Code.E201, f"Unbound name {name!r}", f"Declare {name!r} first.", span)
        case statics.DuplicateName(name, kind):
            return syntax.diag_err(
                diagnostics.Code.E202, f"Duplicate {kind} {name!r}", f"Rename duplicate {name!r}.", span
            )
        case statics.TypeMismatch(exp, act, ctx):
            return syntax.diag_err(
                diagnostics.Code.E203, f"Type mismatch in {ctx}: expected {exp}, got {act}", "Match declared type.", span
            )
        case statics.MissingInput(target, port):
            return syntax.diag_err(
                diagnostics.Code.E204, f"Missing input {port!r} for {target!r}", f"Pass `{port}` in `in:`.", span
            )
        case statics.NonExhaustive(missing, extra):
            parts: list[str] = []
            if missing:
                parts.append(f"missing {sorted(missing)}")
            if extra:
                parts.append(f"extra {sorted(extra)}")
            detail = ", ".join(parts)
            return syntax.diag_err(
                diagnostics.Code.E205, f"Non-exhaustive match ({detail})", "Cover every Sum arm once.", span
            )
        case statics.BadPredicate(reason):
            return syntax.diag_err(diagnostics.Code.E206, f"Invalid predicate: {reason}", "Fix predicate types.", span)
        case _:
            assert_never(err)


def _split_default(text: str) -> tuple[str, str | None]:
    depth = 0
    in_str = False
    for i, ch in enumerate(text):
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_str = not in_str
        elif not in_str:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif ch == "=" and depth == 0:
                return text[:i].strip(), text[i + 1:].strip()
    return text.strip(), None


def _scalar_val(val: Any) -> tuple[abt.Val, types.Type] | None:
    if isinstance(val, bool):
        return abt.BoolVal(bool(val)), types.BOOL
    if isinstance(val, int):
        return abt.IntVal(int(val)), types.INT
    if isinstance(val, float) and math.isfinite(val):
        return abt.FloatVal(float(val)), types.FLOAT
    if isinstance(val, str):
        return abt.StringVal(str(val)), types.STRING
    if val is None:
        return abt.UNIT_VAL, types.UNIT
    return None


def _any_val(val: Any, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]) -> abt.Val | None:
    if (sv := _scalar_val(val)) is not None:
        return sv[0]
    if isinstance(val, list):
        start = len(diags)
        items = [iv for item in val if (iv := _any_val(item, span, diags)) is not None]
        return abt.ListVal(tuple(items)) if len(diags) == start else None
    if isinstance(val, dict):
        start = len(diags)
        pairs: list[tuple[str, abt.Val]] = []
        for k, rv in val.items():
            if not isinstance(k, str):
                _err(diags, diagnostics.Code.E203, f"Map key must be String, got {k!r}", "Use string keys.", span)
            elif (iv := _any_val(rv, span, diags)) is not None:
                pairs.append((k, iv))
        return abt.MapVal(tuple(pairs)) if len(diags) == start else None
    _err(diags, diagnostics.Code.E203, f"Unsupported Any literal {val!r}", "Use a YAML scalar, list, or map.", span)
    return None


def _check_val(
    val: Any,
    expected: types.Type,
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
) -> abt.Val | None:
    if isinstance(expected, types.AnyT):
        inner = _any_val(val, span, diags)
        return abt.DynVal(inner) if inner is not None else None
    if isinstance(expected, types.SumT) and types.is_opt(expected):
        if val is None:
            return abt.InjVal("Null", abt.UNIT_VAL)
        iv = _check_val(val, expected.arms["Some"], span, diags)
        return abt.InjVal("Some", iv) if iv is not None else None
    if isinstance(expected, types.SumT) and types.is_enum(expected) and isinstance(val, str):
        if val in expected.arms:
            return abt.InjVal(val, abt.UNIT_VAL)
        _err(diags, diagnostics.Code.E203, f"Unknown Enum {val!r}", f"Use one of: {', '.join(expected.arms)}.", span)
        return None
    if isinstance(expected, types.SumT) and syntax.is_union_sum(expected):
        hits: list[tuple[str, abt.Val]] = []
        for lbl, arm in expected.items:
            probe: list[diagnostics.Diagnostic] = []
            mv = _check_val(val, arm, span, probe)
            if not probe and mv is not None:
                hits.append((lbl, mv))
        if len(hits) == 1:
            return abt.InjVal(hits[0][0], hits[0][1])
        msg = f"Ambiguous literal ({', '.join(h[0] for h in hits)})" if hits else "Literal matches no union arm"
        _err(diags, diagnostics.Code.E203, msg, "Disambiguate or match a union arm.", span)
        return None
    if (sv := _scalar_val(val)) is not None and sv[1] == expected:
        return sv[0]
    if isinstance(expected, types.ListT) and isinstance(val, list):
        start = len(diags)
        vs = [v for it in val if (v := _check_val(it, expected.elem, span, diags)) is not None]
        return abt.ListVal(tuple(vs)) if len(diags) == start else None
    if isinstance(expected, types.MapT) and isinstance(val, dict):
        start = len(diags)
        mp: list[tuple[str, abt.Val]] = []
        for k, rv in val.items():
            if not isinstance(k, str):
                _err(diags, diagnostics.Code.E203, f"Map key must be String, got {k!r}", "Use string keys.", span)
            elif (v := _check_val(rv, expected.value, span, diags)) is not None:
                mp.append((k, v))
        return abt.MapVal(tuple(mp)) if len(diags) == start else None
    if isinstance(expected, types.RecordT) and isinstance(val, dict):
        start = len(diags)
        expected_keys = {fn for fn, _ in expected.items}
        for extra_k in val:
            if extra_k not in expected_keys:
                _err(
                    diags,
                    diagnostics.Code.E203,
                    f"Unexpected record field {extra_k!r}",
                    "Remove unknown field.",
                    span,
                )
        rp: list[tuple[str, abt.Val]] = []
        for fn, ft in expected.items:
            if fn not in val:
                _err(diags, diagnostics.Code.E203, f"Missing field {fn!r}", f"Add `{fn}`.", span)
            elif (fv := _check_val(val[fn], ft, span, diags)) is not None:
                rp.append((fn, fv))
        return abt.RecordVal(tuple(rp)) if len(diags) == start else None
    _err(diags, diagnostics.Code.E203, f"Literal does not match {expected}", "Match expected type.", span)
    return None


def check_yaml_literal(
    val: Any, expected: types.Type, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Expr | None, tuple[diagnostics.Diagnostic, ...]]:
    """Bidirectionally check a YAML 1.2 literal value against a Kernel Type (§3.2)."""
    diags: list[diagnostics.Diagnostic] = []
    checked = _check_val(val, expected, span, diags)
    return (abt.Lit(checked, expected), ()) if checked is not None and not diags else (None, tuple(diags))


def coerce_expr(
    expr: abt.Expr, actual: types.Type, expected: types.Type, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Expr | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate an already-typed expression into `expected` per §3.2 coercion rules."""
    if actual == expected:
        return expr, ()
    if isinstance(expected, types.AnyT):
        return abt.BoxExpr(expr), ()
    if types.refines(actual, expected):
        return abt.WidenExpr(expr, expected), ()
    if isinstance(expected, types.SumT) and syntax.is_union_sum(expected):
        hits: list[tuple[str, abt.Expr]] = []
        for lbl, arm in expected.items:
            coerced, cdiags = coerce_expr(expr, actual, arm, span)
            if not cdiags and coerced is not None:
                hits.append((lbl, coerced))
        if len(hits) == 1:
            return abt.InjExpr(hits[0][0], hits[0][1], expected), ()
    if isinstance(expected, types.SumT) and types.is_opt(expected):
        inner, idg = coerce_expr(expr, actual, expected.arms["Some"], span)
        if not idg and inner is not None:
            return abt.InjExpr("Some", inner, expected), ()
    if (
        isinstance(actual, types.SumT)
        and isinstance(expected, types.SumT)
        and types.is_enum(actual)
        and types.is_enum(expected)
        and set(actual.arms) <= set(expected.arms)
    ):
        arms = tuple(abt.CaseArm(lbl, "_", abt.InjExpr(lbl, abt.Lit(abt.UNIT_VAL), expected)) for lbl in actual.arms)
        return abt.CaseExpr(expr, arms), ()
    if isinstance(actual, types.RecordT) and isinstance(expected, types.RecordT):
        if set(expected.fields) <= set(actual.fields) and all(actual.fields[k] == v for k, v in expected.fields.items()):
            return abt.RecordExpr(tuple((k, abt.FieldExpr(expr, k)) for k in expected.fields)), ()
    return None, (
        syntax.diag_err(diagnostics.Code.E203, f"Cannot coerce {actual} to {expected}", "Match expected type.", span),
    )


def _parse_port(
    name: str, text: str, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> abt.PortDecl | None:
    type_s, def_s = _split_default(text)
    kt, td = syntax.parse_type_expr(type_s, span)
    diags.extend(td)
    if kt is None:
        return None
    val: abt.Val | None = None
    if def_s is not None:
        raw, yd = syntax.parse_yaml(def_s, span.path if span else "<default>")
        diags.extend(yd)
        if yd or (val := _check_val(raw, kt, span, diags)) is None:
            return None
    return abt.PortDecl(name, kt, val)


def _parse_output(
    name: str, text: str, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> abt.OutputDecl | None:
    type_s, cap_s = _split_default(text)
    if cap_s is None:
        _err(
            diags,
            diagnostics.Code.E102,
            f"Invalid output {text!r}",
            'Use `<Type> = glob("...") | path("...") | stdout | stderr | text(...)`.',
            span,
        )
        return None
    typ, td = syntax.parse_type_expr(type_s, span)
    diags.extend(td)
    if typ is None:
        return None
    cap, cd = syntax.parse_out_capture(cap_s, span)
    diags.extend(cd)
    if cap is None:
        return None
    if isinstance(cap, abt.TextOfCapture) and typ != types.STRING:
        _err(diags, diagnostics.Code.E203, "`text(...)` requires String", "Use `String = text(...)`.", span)
        return None
    if isinstance(cap, (abt.StdoutCapture, abt.StderrCapture)) and not isinstance(typ, types.FileT):
        stream = "stdout" if isinstance(cap, abt.StdoutCapture) else "stderr"
        _err(
            diags,
            diagnostics.Code.E203,
            f"`= {stream}` captures File; use `String = text({stream})` for text",
            f"Use `File = {stream}` or `String = text({stream})`.",
            span,
        )
        return None
    return abt.OutputDecl(name, typ, cap)


def _scheduler_string(
    raw: NeedsDict, key: str, path: str, diags: list[diagnostics.Diagnostic]
) -> str | None:
    if key == "gpu_runtime":
        value = raw.get("gpu_runtime")
    elif key == "gpu_capability":
        value = raw.get("gpu_capability")
    else:
        return None
    if value is None:
        return None
    if isinstance(value, str) and value.strip():
        return value
    _err(
        diags,
        diagnostics.Code.E102,
        f"`{key}` must be a non-blank string",
        f"Omit `{key}` or set a non-blank string.",
        syntax.span_of(raw, path, key),
    )
    return None


def _elab_needs(
    raw: NeedsDict | None,
    raw_env: Mapping[str, str] | None,
    path: str,
    diags: list[diagnostics.Diagnostic],
) -> abt.Needs:
    env_pairs: list[tuple[str, abt.Template]] = []
    if raw_env:
        for k, v in raw_env.items():
            tmpl, td = syntax.parse_str_template(v, syntax.span_of(raw_env, path, k))
            diags.extend(td)
            if tmpl is not None:
                env_pairs.append((k, tmpl))
    if not raw:
        return abt.Needs(env=tuple(env_pairs))
    mem = (
        syntax.parse_quantity(raw["memory"], "bytes", syntax.span_of(raw, path, "memory"))
        if "memory" in raw
        else (None, ())
    )
    disk = (
        syntax.parse_quantity(raw["disk"], "bytes", syntax.span_of(raw, path, "disk"))
        if "disk" in raw
        else (None, ())
    )
    time_s = (
        syntax.parse_quantity(raw["time"], "time", syntax.span_of(raw, path, "time"))
        if "time" in raw
        else (None, ())
    )
    diags.extend(mem[1] + disk[1] + time_s[1])
    return abt.Needs(
        raw.get("cores"),
        mem[0],
        disk[0],
        raw.get("gpus"),
        time_s[0],
        raw.get("network"),
        tuple(env_pairs),
        _scheduler_string(raw, "gpu_runtime", path, diags),
        _scheduler_string(raw, "gpu_capability", path, diags),
    )


def _check_task_result(
    task: abt.Task, span: diagnostics.SourceSpan | None
) -> tuple[abt.Task | None, tuple[diagnostics.Diagnostic, ...]]:
    errs = statics.check_task(task, span)
    return (None, tuple(static_error_to_diagnostic(e) for e in errs)) if errs else (task, ())


def elaborate_tool(doc: ToolWicDoc) -> tuple[abt.Task | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate a Stage-1 validated ToolWicDoc into a verified Kernel ExecTask or ScriptTask."""
    data = doc.data
    path = doc.path
    diags: list[diagnostics.Diagnostic] = []
    in_map = data.get("inputs") or {}
    out_map = data.get("outputs") or {}
    ports = [p for n, d in in_map.items() if (p := _parse_port(n, d, syntax.span_of(in_map, path, n), diags)) is not None]
    pts = {p.name: p.typ for p in ports}
    outs = [
        o for n, d in out_map.items() if (o := _parse_output(n, d, syntax.span_of(out_map, path, n), diags)) is not None
    ]
    needs = _elab_needs(data.get("needs"), data.get("env"), path, diags)
    stages: list[abt.Stage] = []
    for stg in data.get("stage") or ():
        sspan = syntax.span_of(stg, path)
        if "input" in stg:
            in_stg = cast(StageInputDict, stg)
            at, td = syntax.parse_str_template(in_stg["as"], sspan)
            diags.extend(td)
            if at is not None:
                stages.append(abt.StageInput(in_stg["input"], at, in_stg.get("writable", False)))
        elif "text" in stg and "as" in stg:
            nt, nd = syntax.parse_str_template(stg["as"], sspan)
            ct, cd = syntax.parse_str_template(stg["text"], sspan)
            diags.extend(nd + cd)
            if nt is not None and ct is not None:
                stages.append(abt.StageText(nt, ct))
        else:
            _err(diags, diagnostics.Code.E102, "Stage needs `input:`+`as:` or `text:`+`as:`", "Complete stage.", sspan)
    if diags:
        return None, tuple(diags)

    labels = frozenset(data.get("labels") or ())
    container = data.get("container")
    if "script" in data:
        raw_script = data["script"]
        if isinstance(raw_script, str):
            body_s = raw_script
            interp: tuple[str, ...] = ("bash", "-euo", "pipefail")
        else:
            body_s = raw_script["body"]
            raw_interp = raw_script["interp"]
            if raw_interp == "bash":
                interp = ("bash", "-euo", "pipefail")
            elif isinstance(raw_interp, str):
                interp = (raw_interp,)
            else:
                interp = tuple(raw_interp)
        task_s = abt.ScriptTask(
            data["tool"], tuple(ports), tuple(outs), body_s, interp, container, tuple(stages), needs, labels
        )
        return _check_task_result(task_s, doc.span)

    raw_cmd = data["command"] if "command" in data else data["entrypoint"]
    words, wd = syntax.parse_cmd_template(raw_cmd, pts, doc.span)
    if wd or words is None:
        return None, wd
    stdout_t, sd = syntax.parse_str_template(data["stdout"], doc.span) if "stdout" in data else (None, ())
    stderr_t, ed = syntax.parse_str_template(data["stderr"], doc.span) if "stderr" in data else (None, ())
    if sd or ed:
        return None, sd + ed
    if "entrypoint" in data:
        if not container:
            return None, (
                syntax.diag_err(
                    diagnostics.Code.E102, "`entrypoint:` requires `container:`", "Add `container:`.", doc.span
                ),
            )
        exec_cmd: abt.ExecCmd = abt.Entrypoint(container, words)
    else:
        if not words:
            return None, (
                syntax.diag_err(diagnostics.Code.E102, "`command:` cannot be empty", "Provide a program.", doc.span),
            )
        exec_cmd = abt.Command(words[0], words[1:], container)
    stdin_ref = abt.PortRef(data["stdin"]) if "stdin" in data else None
    task = abt.ExecTask(
        data["tool"], tuple(ports), tuple(outs), exec_cmd, stdin_ref, stdout_t, stderr_t, tuple(stages), needs, labels
    )
    return _check_task_result(task, doc.span)


def _resolve_ref(
    val: Any, span: diagnostics.SourceSpan, env: Mapping[str, types.Type], diags: list[diagnostics.Diagnostic]
) -> tuple[abt.Expr | None, types.Type | None]:
    if not (isinstance(val, TaggedScalar) and syntax.tag_of(val) == "!*"):
        return None, None
    ref = str(val.value)
    segs = ref.split(".")
    if segs[0] not in env:
        _err(diags, diagnostics.Code.E201, f"Unbound `!* {ref}`", f"Bind `{segs[0]}` first.", span)
        return None, None
    expr: abt.Expr = abt.Var(segs[0])
    cur = env[segs[0]]
    for fld in segs[1:]:
        if not isinstance(cur, types.RecordT) or fld not in cur.fields:
            _err(diags, diagnostics.Code.E203, f"Unknown field {fld!r} on {cur}", "Check Record fields.", span)
            return None, None
        expr = abt.FieldExpr(expr, fld)
        cur = cur.fields[fld]
    return expr, cur


def _contains_ref_tag(raw: Any) -> bool:
    if isinstance(raw, TaggedScalar) and syntax.tag_of(raw) == "!*":
        return True
    if isinstance(raw, list):
        return any(_contains_ref_tag(it) for it in raw)
    if isinstance(raw, dict):
        return any(_contains_ref_tag(v) for v in raw.values())
    return False


def _elab_val(
    raw: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if isinstance(raw, TaggedScalar) and syntax.tag_of(raw) == "!*":
        expr, act = _resolve_ref(raw, span, env, diags)
        if expr is None or act is None or expected is None:
            return expr, act
        coerced, cd = coerce_expr(expr, act, expected, span)
        diags.extend(cd)
        return (coerced, expected) if coerced is not None else (None, None)
    if _contains_ref_tag(raw):
        return _elab_compound_val(raw, expected, span, env, diags)
    if expected is not None:
        le, ld = check_yaml_literal(raw, expected, span)
        diags.extend(ld)
        return (le, expected) if le is not None else (None, None)
    if (sv := _scalar_val(raw)) is not None:
        return abt.Lit(sv[0], sv[1]), sv[1]
    _err(diags, diagnostics.Code.E203, "Literal needs a type context", "Provide expected type.", span)
    return None, None


def _elab_compound_val(
    raw: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    start = len(diags)
    if isinstance(expected, types.SumT) and types.is_opt(expected):
        ie, _ = _elab_val(raw, expected.arms["Some"], span, env, diags)
        return (abt.InjExpr("Some", ie, expected), expected) if ie is not None else (None, None)
    if isinstance(expected, types.ListT) and isinstance(raw, list):
        items: list[abt.Expr] = []
        for idx, it in enumerate(raw):
            ie, _ = _elab_val(it, expected.elem, syntax.span_of(raw, span.path, idx), env, diags)
            if ie is not None:
                items.append(ie)
        return (abt.ListExpr(tuple(items), expected.elem), expected) if len(diags) == start else (None, None)
    if isinstance(expected, types.RecordT) and isinstance(raw, dict):
        expected_keys = set(expected.fields)
        for ek in raw:
            if ek not in expected_keys:
                _err(diags, diagnostics.Code.E203, f"Unexpected record field {ek!r}", "Remove unknown field.", span)
        fields: list[tuple[str, abt.Expr]] = []
        for fn, ft in expected.items:
            if fn not in raw:
                _err(diags, diagnostics.Code.E203, f"Missing field {fn!r}", f"Add `{fn}`.", span)
            else:
                f_pair = _elab_val(raw[fn], ft, syntax.span_of(raw, span.path, fn), env, diags)
                if f_pair[0] is not None:
                    fields.append((fn, f_pair[0]))
        return (abt.RecordExpr(tuple(fields)), expected) if len(diags) == start else (None, None)
    if isinstance(expected, types.SumT) and syntax.is_union_sum(expected):
        hits: list[tuple[str, abt.Expr]] = []
        for lbl, arm_t in expected.items:
            arm_diags: list[diagnostics.Diagnostic] = []
            ae, _ = _elab_val(raw, arm_t, span, env, arm_diags)
            if ae is not None and not arm_diags:
                hits.append((lbl, ae))
        if len(hits) == 1:
            return abt.InjExpr(hits[0][0], hits[0][1], expected), expected
    if isinstance(expected, types.SumT) and isinstance(raw, dict) and len(raw) == 1:
        tag, payload = next(iter(raw.items()))
        if isinstance(tag, str) and tag in expected.arms:
            pe, _ = _elab_val(payload, expected.arms[tag], syntax.span_of(raw, span.path, tag), env, diags)
            return (abt.InjExpr(tag, pe, expected), expected) if pe is not None else (None, None)
    if expected is None and isinstance(raw, dict):
        inferred_fields: list[tuple[str, abt.Expr, types.Type]] = []
        for fk, fv in raw.items():
            field_e, field_t = _elab_val(fv, None, syntax.span_of(raw, span.path, fk), env, diags)
            if isinstance(fk, str) and field_e is not None and field_t is not None:
                inferred_fields.append((fk, field_e, field_t))
        if len(diags) == start:
            rec_t = types.RecordT({k: t for k, _, t in inferred_fields})
            return abt.RecordExpr(tuple((k, e) for k, e, _ in inferred_fields)), rec_t
    _err(diags, diagnostics.Code.E203, f"Compound binding does not match {expected}", "Match expected type.", span)
    return None, None


def _claim_binder(
    name: str, used: set[str], span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> bool:
    if name in used:
        _err(diags, diagnostics.Code.E202, f"Duplicate binder {name!r}", "Use a unique name.", span)
        return False
    used.add(name)
    return True


_STEP_KINDS: tuple[str, ...] = (
    "run", "match", "choose", "flatten", "zip", "product", "group_by", "join", "box", "unbox",
)


def _elab_arm(
    body: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    path: str,
    env: Mapping[str, types.Type],
    used: set[str],
    counter: list[int],
    step_var: Mapping[str, str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if isinstance(body, dict) and any(k in body for k in _STEP_KINDS):
        return _elab_step_expr(
            cast("StepDict", body), path, env, used, counter, step_var, resolver, diags, span=span
        )
    return _elab_val(body, expected, span, env, diags)


def _elab_inline_run(
    inline: ToolDict | WorkflowDict, path: str, resolver: syntax.ToolResolver
) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate the tool or workflow document written in place in a step's `run:`."""
    span = syntax.span_of(inline, path)
    if "tool" in inline:
        return elaborate_tool(ToolWicDoc(cast("ToolDict", inline), path, span))
    return elaborate_workflow(WorkflowWicDoc(inline, path, span), resolver)


def _elab_step_body(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    used: set[str],
    counter: list[int],
    step_var: Mapping[str, str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    span: diagnostics.SourceSpan | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    sspan = span if span is not None and getattr(step, "lc", None) is None else syntax.span_of(step, path)
    if "run" in step:
        ref = step["run"]
        target, rd = resolver.resolve(ref, sspan) if isinstance(ref, str) else _elab_inline_run(ref, path, resolver)
        diags.extend(rd)
        ref = ref if isinstance(ref, str) else target.name if target is not None else "run"
        if target is None:
            return None, None
        in_map = step.get("in") or {}
        bargs: list[tuple[str, abt.Expr]] = []
        for p in target.inputs:
            if p.name in in_map:
                ae, _ = _elab_val(in_map[p.name], p.typ, syntax.span_of(in_map, path, p.name), env, diags)
                if ae is not None:
                    bargs.append((p.name, ae))
            elif p.default is not None:
                bargs.append((p.name, abt.Lit(p.default, p.typ)))
            elif types.is_opt(p.typ) and isinstance(p.typ, types.SumT):
                bargs.append((p.name, abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), p.typ)))
            else:
                _err(diags, diagnostics.Code.E204, f"Missing input {p.name!r} for {ref!r}", f"Pass `{p.name}`.", sspan)
        known = {p.name for p in target.inputs}
        for ek in in_map:
            if ek not in known:
                _err(
                    diags,
                    diagnostics.Code.E203,
                    f"Unknown input {ek!r} for {ref!r}",
                    f"Allowed: {', '.join(sorted(known))}.",
                    syntax.span_of(in_map, path, ek),
                )
        out_rec = (
            types.RecordT(statics.check_workflow(target).output_types)
            if isinstance(target, abt.Workflow)
            else types.RecordT({o.name: o.typ for o in target.outputs})
        )
        return abt.CallExpr(target, tuple(bargs)), out_rec

    if "match" in step:
        mt = step["match"]
        se, st = _resolve_ref(mt["on"], syntax.span_of(mt, path, "on"), env, diags)
        if se is None or st is None:
            return None, None
        if not isinstance(st, types.SumT):
            _err(
                diags,
                diagnostics.Code.E203,
                f"`match` needs Sum, got {st}",
                "Match on Sum/Opt/Enum.",
                syntax.span_of(mt, path),
            )
            return None, None
        arms: list[abt.CaseArm] = []
        arm_t: types.Type | None = None
        cases = mt["cases"]
        for raw_lbl, arm in cases.items():
            lbl = "Null" if raw_lbl is None else str(raw_lbl)
            body = arm
            aenv = dict(env)
            if isinstance(arm, dict) and "as" in arm:
                bname = str(arm["as"].value)
                _claim_binder(bname, used, syntax.span_of(arm, path, "as"), diags)
                rest = {k: v for k, v in arm.items() if k != "as"}
                body = rest["then"] if set(rest) == {"then"} else rest
                pt = st.arms.get(lbl)
                if pt is not None:
                    aenv[bname] = pt
            else:
                bname = "_"
            be, bt = _elab_arm(
                body, arm_t, syntax.span_of(cases, path, raw_lbl), path, aenv, used, counter, step_var, resolver, diags
            )
            if be is not None:
                arms.append(abt.CaseArm(lbl, bname, be))
                arm_t = arm_t or bt
        return abt.CaseExpr(se, tuple(arms)), arm_t

    if "choose" in step:
        ch = step["choose"]
        if not ch or "else" not in ch[-1]:
            _err(
                diags,
                diagnostics.Code.E102,
                "`choose` must end with an `{ else: ... }` arm",
                "Add final `{ else: ... }` arm.",
                syntax.span_of(step, path, "choose"),
            )
            return None, None
        default_arm = cast(ChooseElseDict, ch[-1])
        de, dt = _elab_arm(
            default_arm["else"],
            None,
            syntax.span_of(default_arm, path, "else"),
            path,
            env,
            used,
            counter,
            step_var,
            resolver,
            diags,
        )
        brs: list[abt.ChooseBranch] = []
        for raw_br in ch[:-1]:
            br = cast(ChooseWhenDict, raw_br)
            ep, pd = syntax.parse_pred(br["when"], env, syntax.span_of(br, path, "when"))
            diags.extend(pd)
            rest = {k: v for k, v in br.items() if k != "when"}
            is_then = set(rest) == {"then"}
            body = rest["then"] if is_then else rest
            bspan = syntax.span_of(br, path, "then") if is_then else syntax.span_of(br, path)
            be, _ = _elab_arm(body, dt, bspan, path, env, used, counter, step_var, resolver, diags)
            if ep is not None and be is not None:
                brs.append(abt.ChooseBranch(ep, be))
        return (abt.ChooseExpr(tuple(brs), de), dt) if de is not None else (None, None)
    return _elab_collection_or_dyn_step(step, path, env, sspan, diags)


def _elab_collection_or_dyn_step(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    sspan: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if "flatten" in step:
        fspan = syntax.span_of(step, path, "flatten")
        fe, ft = _elab_val(step["flatten"], None, fspan, env, diags)
        if fe is None or ft is None:
            return None, None
        if not (isinstance(ft, types.ListT) and isinstance(ft.elem, types.ListT)):
            _err(diags, diagnostics.Code.E203,
                 f"`flatten` requires List(List(T)), got {ft}", "Pass a nested List.", fspan)
            return None, None
        return abt.FlattenExpr(fe), ft.elem

    if "zip" in step or "product" in step:
        op_key: Literal["zip", "product"] = "zip" if "zip" in step else "product"
        raw_items = step["zip"] if op_key == "zip" else step["product"]
        kspan = syntax.span_of(step, path, op_key)
        exprs: list[abt.Expr] = []
        elem_types: list[types.Type] = []
        for idx, item in enumerate(raw_items):
            ispan = syntax.span_of(raw_items, path, idx)
            ie, it = _elab_val(item, None, ispan, env, diags)
            if ie is None or it is None:
                return None, None
            if not isinstance(it, types.ListT):
                _err(diags, diagnostics.Code.E203,
                     f"`{op_key}` requires List operands, got {it}", "Pass List values.", ispan)
                return None, None
            exprs.append(ie)
            elem_types.append(it.elem)
        if not exprs:
            _err(diags, diagnostics.Code.E102,
                 f"`{op_key}` requires at least one List", "Provide one or more Lists.", kspan)
            return None, None
        rec_t = types.RecordT({f"_{i}": t for i, t in enumerate(elem_types)})
        out_e: abt.Expr = abt.ZipExpr(tuple(exprs)) if op_key == "zip" else abt.ProductExpr(tuple(exprs))
        return out_e, types.ListT(rec_t)

    if "group_by" in step:
        gb = step["group_by"]
        gspan = syntax.span_of(gb, path)
        ge, gt = _elab_val(gb["over"], None, syntax.span_of(gb, path, "over"), env, diags)
        if ge is None or gt is None:
            return None, None
        key_name = gb["key"]
        if not (isinstance(gt, types.ListT) and isinstance(gt.elem, types.RecordT)):
            _err(diags, diagnostics.Code.E203,
                 f"`group_by` requires List(Record), got {gt}", "Pass a List(Record).", gspan)
            return None, None
        key_t = gt.elem.fields.get(key_name)
        if key_t not in (types.INT, types.STRING):
            _err(
                diags,
                diagnostics.Code.E203,
                f"`group_by` key {key_name!r} must be Int or String on {gt.elem}",
                "Group on an Int or String Record field.",
                syntax.span_of(gb, path, "key"),
            )
            return None, None
        assert key_t is not None
        res_t = types.ListT(types.RecordT({"key": key_t, "items": types.ListT(gt.elem)}))
        return abt.GroupByExpr(ge, key_name), res_t

    if "join" in step:
        jn = step["join"]
        jspan = syntax.span_of(jn, path)
        le, lt = _elab_val(jn["left"], None, syntax.span_of(jn, path, "left"), env, diags)
        re_e, rt = _elab_val(jn["right"], None, syntax.span_of(jn, path, "right"), env, diags)
        if le is None or lt is None or re_e is None or rt is None:
            return None, None
        raw_on = jn["on"]
        if isinstance(raw_on, str):
            lk = raw_on
            rk = raw_on
        else:
            lk = raw_on[0]
            rk = raw_on[1]
        if not (
            isinstance(lt, types.ListT)
            and isinstance(lt.elem, types.RecordT)
            and isinstance(rt, types.ListT)
            and isinstance(rt.elem, types.RecordT)
        ):
            _err(diags, diagnostics.Code.E203, "`join` requires List(Record) operands", "Pass two List(Record) inputs.", jspan)
            return None, None
        lkt = lt.elem.fields.get(lk)
        rkt = rt.elem.fields.get(rk)
        if lkt not in (types.INT, types.STRING) or lkt != rkt:
            _err(
                diags,
                diagnostics.Code.E203,
                f"`join` keys ({lk!r}: {lkt}, {rk!r}: {rkt}) must match and be Int or String",
                "Join on matching Int or String Record fields.",
                syntax.span_of(jn, path, "on"),
            )
            return None, None
        assert lkt is not None
        joined_t = types.ListT(types.RecordT({"key": lkt, "left": lt.elem, "right": rt.elem}))
        return abt.JoinExpr(le, re_e, lk, rk), joined_t

    if "box" in step:
        bspan = syntax.span_of(step, path, "box")
        be, bt = _elab_val(step["box"], None, bspan, env, diags)
        if be is None or bt is None:
            return None, None
        return abt.BoxExpr(be), types.ANY

    if "unbox" in step:
        ub = step["unbox"]
        uspan = syntax.span_of(ub, path)
        ve, vt = _elab_val(ub["value"], None, syntax.span_of(ub, path, "value"), env, diags)
        as_t, td = syntax.parse_type_expr(ub["as"], syntax.span_of(ub, path, "as"))
        diags.extend(td)
        if ve is None or vt is None or as_t is None:
            return None, None
        if not isinstance(vt, types.AnyT):
            _err(diags, diagnostics.Code.E203, f"`unbox` requires Any operand, got {vt}", "Pass an `Any` value.", uspan)
            return None, None
        return abt.UnboxExpr(ve, as_t), as_t
    return None, None


def project_output_type(step_t: types.Type, port: str) -> types.Type | None:
    """Compute the projected type of binding `out: { port: !& x }` on a step result."""
    match step_t:
        case types.RecordT() as rec if port in rec.fields:
            return rec.fields[port]
        case types.ListT(inner):
            return types.ListT(p) if (p := project_output_type(inner, port)) is not None else None
        case types.SumT() as opt if types.is_opt(opt):
            return types.opt_t(p) if (p := project_output_type(opt.arms["Some"], port)) is not None else None
        case _:
            return None


def _project_expr(
    target: abt.Expr, step_t: types.Type, port: str, counter: list[int]
) -> tuple[abt.Expr, types.Type]:
    match step_t:
        case types.RecordT() as rec:
            return abt.FieldExpr(target, port), rec.fields[port]
        case types.ListT(inner):
            c = counter[0]
            counter[0] += 1
            sub_e, sub_t = _project_expr(abt.Var(f"_i{c}"), inner, port, counter)
            return abt.MapExpr(f"_i{c}", sub_e, target), types.ListT(sub_t)
        case types.SumT() as opt if types.is_opt(opt):
            c = counter[0]
            counter[0] += 1
            sub_e, sub_t = _project_expr(abt.Var(f"_s{c}"), opt.arms["Some"], port, counter)
            res_t = types.opt_t(sub_t)
            arms = (
                abt.CaseArm("Some", f"_s{c}", abt.InjExpr("Some", sub_e, res_t)),
                abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), res_t)),
            )
            return abt.CaseExpr(target, arms), res_t
        case _:
            raise AssertionError(f"Unreachable projection type: {step_t}")


def _project_output(
    sbind: str,
    step_t: types.Type,
    port: str,
    counter: list[int],
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if project_output_type(step_t, port) is None:
        _err(diags, diagnostics.Code.E203, f"Output {port!r} not found on {step_t}", "Check port name.", span)
        return None, None
    return _project_expr(abt.Var(sbind), step_t, port, counter)


def _subst_zip(node: Any, aliases: Mapping[str, tuple[str, str]]) -> Any:
    if isinstance(node, abt.Var) and node.name in aliases:
        zvar, fld = aliases[node.name]
        return abt.FieldExpr(abt.Var(zvar), fld)
    if isinstance(node, abt.PVar) and node.name in aliases:
        zvar, fld = aliases[node.name]
        return abt.PField(abt.PVar(zvar), fld)
    if isinstance(node, tuple):
        return tuple(_subst_zip(x, aliases) for x in node)
    skip = (abt.Lit, abt.PLit, abt.ExecTask, abt.ScriptTask, abt.OpaqueTask, abt.CodeTask, abt.Workflow, abt.StepMeta)
    if is_dataclass(node) and not isinstance(node, skip):
        node_types = (
            abt.RecordExpr, abt.FieldExpr, abt.ListExpr, abt.InjExpr, abt.WidenExpr, abt.BoxExpr, abt.UnboxExpr,
            abt.CallExpr, abt.CaseArm, abt.CaseExpr, abt.GuardExpr, abt.ChooseBranch, abt.ChooseExpr,
            abt.TolerateExpr, abt.AfterExpr, abt.MapExpr, abt.ZipExpr, abt.ProductExpr, abt.FlattenExpr,
            abt.GroupByExpr, abt.JoinExpr, abt.LoopExpr,
            abt.PField, abt.PIndex, abt.PIsTag, abt.PNot, abt.PAnd, abt.POr, abt.PCmp,
        )
        if isinstance(node, node_types):
            return replace(node, **{f.name: _subst_zip(getattr(node, f.name), aliases) for f in fields(node)})
    return node


def _elab_map_clause(
    mp: MapDict,
    path: str,
    env: Mapping[str, types.Type],
    used: set[str],
    counter: list[int],
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, str | None, dict[str, types.Type], dict[str, tuple[str, str]]]:
    mspan = syntax.span_of(mp, path)
    raw_as = mp["as"]
    raw_over = mp["over"]
    if isinstance(raw_as, list):
        if not isinstance(raw_over, list) or len(raw_over) != len(raw_as) or not raw_as:
            _err(diags, diagnostics.Code.E102, "Lockstep map requires non-empty equal-length `over` and `as` lists",
                 "Match `over` and `as` list lengths.", mspan)
            return None, None, {}, {}
        if len(raw_as) == 1:
            single_mp: Any = {"over": raw_over[0], "as": raw_as[0]}
            if mp.get("drop_nulls"):
                single_mp["drop_nulls"] = True
            return _elab_map_clause(single_mp, path, env, used, counter, diags)
        if mp.get("drop_nulls"):
            _err(diags, diagnostics.Code.E102, "`drop_nulls` is only supported on single-list `map`",
                 "Filter nulls before lockstep mapping.", mspan)
            return None, None, {}, {}
        oes: list[abt.Expr] = []
        bound: dict[str, types.Type] = {}
        aliases: dict[str, tuple[str, str]] = {}
        c = counter[0]
        counter[0] += 1
        zvar = f"_z{c}"
        for idx, (o_ref, a_tag) in enumerate(zip(raw_over, raw_as)):
            aname = str(a_tag.value)
            _claim_binder(aname, used, syntax.span_of(raw_as, path, idx), diags)
            oe, ot = _resolve_ref(o_ref, syntax.span_of(raw_over, path, idx), env, diags)
            if oe is None or ot is None:
                return None, None, {}, {}
            if not isinstance(ot, types.ListT):
                _err(diags, diagnostics.Code.E203, f"`map.over` needs List, got {ot}", "Pass a List.", mspan)
                return None, None, {}, {}
            oes.append(oe)
            bound[aname] = ot.elem
            aliases[aname] = (zvar, f"_{idx}")
        return abt.ZipExpr(tuple(oes)), zvar, bound, aliases

    avar = str(raw_as.value)
    _claim_binder(avar, used, syntax.span_of(mp, path, "as"), diags)
    oe, ot = _resolve_ref(raw_over, syntax.span_of(mp, path, "over"), env, diags)
    if oe is None or ot is None:
        return None, None, {}, {}
    if not isinstance(ot, types.ListT):
        _err(diags, diagnostics.Code.E203, f"`map.over` needs List, got {ot}", "Pass a List.", mspan)
        return None, None, {}, {}
    et = ot.elem
    if not mp.get("drop_nulls"):
        return oe, avar, {avar: et}, {}
    if not (types.is_opt(et) and isinstance(et, types.SumT)):
        _err(diags, diagnostics.Code.E203, f"`drop_nulls` needs List(Opt(T)), got {ot}", "Use List(Opt(...)).", mspan)
        return oe, avar, {avar: et}, {}
    inner_t = et.arms["Some"]
    c = counter[0]
    counter[0] += 1
    dn_arms = (
        abt.CaseArm("Some", f"_v{c}", abt.ListExpr((abt.Var(f"_v{c}"),), inner_t)),
        abt.CaseArm("Null", "_", abt.ListExpr((), inner_t)),
    )
    return (
        abt.FlattenExpr(abt.MapExpr(f"_o{c}", abt.CaseExpr(abt.Var(f"_o{c}"), dn_arms), oe)),
        avar,
        {avar: inner_t},
        {},
    )


def _wrap_modifiers(
    be: abt.Expr, bt: types.Type, wp: abt.Pred | None, raw_fail: Any
) -> tuple[abt.Expr, types.Type]:
    if raw_fail is None:
        tol = None
    elif raw_fail == "tolerate":
        tol = frozenset({1})
    else:
        tol = frozenset(int(c) for c in raw_fail["tolerate"])
    if wp is not None and tol is not None:
        opt_bt = types.opt_t(bt)
        arms = (
            abt.CaseArm("Some", "_", abt.TolerateExpr(tol, be)),
            abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), opt_bt)),
        )
        return abt.CaseExpr(abt.GuardExpr(wp, abt.RecordExpr(())), arms), opt_bt
    if wp is not None:
        return abt.GuardExpr(wp, be), types.opt_t(bt)
    if tol is not None:
        return abt.TolerateExpr(tol, be), types.opt_t(bt)
    return be, bt


def _elab_step_expr(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    used: set[str],
    counter: list[int],
    step_var: Mapping[str, str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    *,
    span: diagnostics.SourceSpan | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    senv = dict(env)
    raw_mp = step.get("map")
    map_clauses = (raw_mp if isinstance(raw_mp, list) else [raw_mp]) if raw_mp is not None else []
    map_stack: list[tuple[abt.Expr, str, dict[str, tuple[str, str]]]] = []
    for mp in map_clauses:
        map_over, map_var, bound, aliases = _elab_map_clause(mp, path, senv, used, counter, diags)
        if map_over is not None and map_var is not None:
            senv.update(bound)
            map_stack.append((map_over, map_var, aliases))

    be, bt = _elab_step_body(step, path, senv, used, counter, step_var, resolver, diags, span)
    if be is None or bt is None:
        return None, None
    wp, pd = (
        syntax.parse_pred(step["when"], senv, syntax.span_of(step, path, "when")) if "when" in step else (None, ())
    )
    diags.extend(pd)
    be, bt = _wrap_modifiers(be, bt, wp, step.get("on_failure"))
    for map_over, map_var, aliases in reversed(map_stack):
        if aliases:
            be = cast(abt.Expr, _subst_zip(be, aliases))
        be = abt.MapExpr(map_var, be, map_over)
        bt = types.ListT(bt)
    if after := step.get("after"):
        be = abt.AfterExpr(tuple(step_var.get(d, d) for d in after), be)
    return be, bt


def elaborate_workflow(
    doc: WorkflowWicDoc, resolver: syntax.ToolResolver
) -> tuple[abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate a Stage-1 validated WorkflowWicDoc into a verified Kernel `abt.Workflow`."""
    data = doc.data
    path = doc.path
    diags: list[diagnostics.Diagnostic] = []
    in_map = data.get("inputs") or {}
    inputs = [
        p for n, d in in_map.items() if (p := _parse_port(n, d, syntax.span_of(in_map, path, n), diags)) is not None
    ]
    env: dict[str, types.Type] = {p.name: p.typ for p in inputs}
    used: set[str] = set(env)
    bindings: list[abt.Binding] = []
    step_var: dict[str, str] = {}
    counter = [0]

    for sname, step in (data.get("steps") or {}).items():
        sspan = syntax.span_of(step, path)
        be, bt = _elab_step_expr(step, path, env, used, counter, step_var, resolver, diags, span=sspan)
        if be is None or bt is None:
            continue

        sbind = f"_step_{sname}"
        meta = abt.StepMeta(sname, frozenset(step.get("labels") or ()), sspan, step.get("title"))
        bindings.append(abt.Binding(sbind, be, meta))
        step_var[sname] = sbind
        env[sbind] = bt

        raw_outs = step.get("out")
        if isinstance(raw_outs, TaggedScalar):
            bname = str(raw_outs.value)
            bspan = syntax.span_of(step, path, "out")
            if _claim_binder(bname, used, bspan, diags):
                bindings.append(abt.Binding(bname, abt.Var(sbind), abt.StepMeta(f"{sname}.out", origin=bspan)))
                env[bname] = bt
        elif isinstance(raw_outs, dict):
            for pname, btag in raw_outs.items():
                bname = str(btag.value)
                bspan = syntax.span_of(raw_outs, path, pname)
                if not _claim_binder(bname, used, bspan, diags):
                    continue
                pe, pt = _project_output(sbind, bt, pname, counter, bspan, diags)
                if pe is not None and pt is not None:
                    bindings.append(abt.Binding(bname, pe, abt.StepMeta(f"{sname}.{pname}", origin=bspan)))
                    env[bname] = pt

    out_map = data.get("outputs") or {}
    wf_outs: list[tuple[str, abt.Expr]] = []
    for on, ov in out_map.items():
        oe, _ = _elab_val(ov, None, syntax.span_of(out_map, path, on), env, diags)
        if oe is not None:
            wf_outs.append((on, oe))
    if any(d.severity is diagnostics.Severity.ERROR for d in diags):
        return None, tuple(diags)
    wf = abt.Workflow(data["workflow"], tuple(inputs), tuple(bindings), tuple(wf_outs), title=data.get("title"))
    checked = statics.check_workflow(wf)
    return (wf, tuple(diags)) if checked.ok else (None, tuple(static_error_to_diagnostic(e) for e in checked.errors))
