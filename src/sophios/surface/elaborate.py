"""Stage 2a coercion elaboration, bidirectional YAML literals, and StaticError mapping (§3.2, §7)."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import math
from pathlib import Path
from typing import Any, assert_never
from ruamel.yaml.comments import TaggedScalar

from sophios import conventions, diagnostics
from sophios.kernel import abt, statics, types
from . import infer, syntax, values
from .schema import (
    EachDict,
    NeedsDict,
    StepDict,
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
    if isinstance(err.origin, diagnostics.SourceSpan):
        span: diagnostics.SourceSpan | None = err.origin
    else:
        raw_span = getattr(err.origin, "span", None)
        span = raw_span if isinstance(raw_span, diagnostics.SourceSpan) else None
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
    match val:
        case bool():
            return abt.BoolVal(val), types.BOOL
        case int():
            return abt.IntVal(val), types.INT
        case float() if math.isfinite(val):
            return abt.FloatVal(val), types.FLOAT
        case str():
            return abt.StringVal(val), types.STRING
        case None:
            return abt.UNIT_VAL, types.UNIT
        case _:
            return None


def _located(loc: str, span: diagnostics.SourceSpan | None) -> str:
    """Resolve a path written in a disk document; leave URIs, absolute paths, and non-disk spans verbatim."""
    if "://" in loc or Path(loc).is_absolute():
        return loc
    if span is None or not Path(span.path).is_absolute():
        return loc
    return (Path(span.path).parent / loc).resolve().as_posix()


def file_input(given: abt.FileVal, port: types.FileT) -> abt.FileVal:
    """The File input `given` for a port of type `port`: its companions are those given, else the port's suffixes
    beside it; its format the one given, else the port's."""
    companions: tuple[tuple[str, abt.FileVal], ...] = given.companions
    if not companions:
        companions = tuple(
            (suffix, abt.FileVal(f"{given.loc}{suffix}", f"{given.basename}{suffix}")) for suffix in sorted(port.companions)
        )
    fmt = given.fmt if given.fmt is not None else port.default_fmt
    return abt.FileVal(given.loc, given.basename, "", fmt, port.enc, companions)


def _yaml_value_policy(span: diagnostics.SourceSpan | None) -> values.ValuePolicy:
    return values.ValuePolicy(
        check_file=lambda raw, ft: (
            file_input(abt.FileVal(loc := _located(raw, span), Path(loc).name), ft) if isinstance(raw, str) else None
        ),
        check_dir=lambda raw, dt: abt.DirVal(_located(raw, span), (), dt.fmt) if isinstance(raw, str) else None,
        check_enum=lambda raw, et: abt.InjVal(raw, abt.UNIT_VAL) if isinstance(raw, str) and raw in et.arms else None,
        null_sentinel=None,
        unit_accepts_null=True,
        any_accepts_null=True,
        allow_tuple=False,
        allow_mapping=False,
        allow_declared_sum=False,
        span=span,
        label="Literal",
    )


def check_yaml_literal(
    val: Any, expected: types.Type, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Expr | None, tuple[diagnostics.Diagnostic, ...]]:
    """Bidirectionally check a YAML 1.2 literal value against a Kernel Type (§3.2)."""
    diags: list[diagnostics.Diagnostic] = []
    checked = values.coerce_value(val, expected, _yaml_value_policy(span), diags)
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
    match expected:
        case types.SumT() if syntax.is_union_sum(expected):
            hits: list[tuple[str, abt.Expr]] = []
            for lbl, arm in expected.items:
                coerced, cdiags = coerce_expr(expr, actual, arm, span)
                if not cdiags and coerced is not None:
                    hits.append((lbl, coerced))
            if len(hits) == 1:
                return abt.InjExpr(hits[0][0], hits[0][1], expected), ()
        case types.SumT() if types.is_opt(expected):
            inner, idg = coerce_expr(expr, actual, expected.arms["Some"], span)
            if not idg and inner is not None:
                return abt.InjExpr("Some", inner, expected), ()
        case types.SumT() if types.is_enum(expected) and types.is_enum(actual) and set(actual.arms) <= set(expected.arms):
            arms = tuple(
                abt.CaseArm(lbl, "_", abt.InjExpr(lbl, abt.Lit(abt.UNIT_VAL), expected)) for lbl in actual.arms
            )
            return abt.CaseExpr(expr, arms), ()
        case types.RecordT() if isinstance(actual, types.RecordT):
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
        if yd or (val := values.coerce_value(raw, kt, _yaml_value_policy(span), diags)) is None:
            return None
    return abt.PortDecl(name, kt, val)


def _parse_output(
    name: str,
    text: str,
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
    *,
    bare: bool = False,
) -> abt.OutputDecl | None:
    type_s, cap_s = _split_default(text)
    if bare:
        if cap_s is not None:
            _err(
                diags,
                diagnostics.Code.E102,
                f"`python:` output {name!r} cannot declare a capture `{cap_s}`",
                "Write only the output type, e.g. `out: File` or `result: List(String)`.",
                span,
            )
            return None
        typ, td = syntax.parse_type_expr(type_s, span)
        diags.extend(td)
        return abt.OutputDecl(name, typ, None) if typ is not None else None
    if cap_s is None:
        _err(
            diags,
            diagnostics.Code.E102,
            f"Invalid output {text!r}",
            'Use `<Type> = glob("...") | path("...") | stdout | stderr | read(...)`.',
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
    match cap:
        case abt.StdoutCapture() | abt.StderrCapture() if not isinstance(typ, types.FileT):
            stream = "stdout" if isinstance(cap, abt.StdoutCapture) else "stderr"
            _err(
                diags,
                diagnostics.Code.E203,
                f"`= {stream}` captures File; use `read({stream})` for data values",
                f"Use `File = {stream}` or `<Type> = read({stream})`.",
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


def _elab_env(
    raw_env: Mapping[str, str] | None,
    path: str,
    diags: list[diagnostics.Diagnostic],
) -> tuple[tuple[str, abt.Template], ...]:
    env_pairs: list[tuple[str, abt.Template]] = []
    if raw_env:
        for k, v in raw_env.items():
            tmpl, td = syntax.parse_str_template(v, syntax.span_of(raw_env, path, k))
            diags.extend(td)
            if tmpl is not None:
                env_pairs.append((k, tmpl))
    return tuple(env_pairs)


def _elab_needs(
    raw: NeedsDict | None,
    path: str,
    diags: list[diagnostics.Diagnostic],
) -> abt.Needs:
    if not raw:
        return abt.Needs()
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
    is_python = "python" in data
    in_map = data.get("inputs") or {}
    out_map = data.get("outputs") or {}
    ports = [p for n, d in in_map.items() if (p := _parse_port(n, d, syntax.span_of(in_map, path, n), diags)) is not None]
    pts = {p.name: p.typ for p in ports}
    outs = [
        o for n, d in out_map.items()
        if (o := _parse_output(n, d, syntax.span_of(out_map, path, n), diags, bare=is_python)) is not None
    ]
    needs = _elab_needs(data.get("needs"), path, diags)
    labels = frozenset(data.get("labels") or ())
    secrets = frozenset(data.get("secrets") or ())
    container = data.get("container")
    if is_python:
        bad_keys = [k for k in ("env", "stage", "args", "stdin", "stdout", "stderr") if k in data]
        for key in bad_keys:
            _err(
                diags,
                diagnostics.Code.E102,
                f"`{key}:` is not allowed on a `python:` tool",
                "Use typed inputs/outputs on `python:` tools, or switch to `script:`.",
                syntax.span_of(data, path, key),
            )
        if not conventions.is_valid_python_fn_ref(data["python"]):
            _err(
                diags,
                diagnostics.Code.E102,
                f"Invalid Python callable reference {data['python']!r}",
                "Use an importable dotted `module.function` path (not `__main__`).",
                syntax.span_of(data, path, "python"),
            )
        if diags:
            return None, tuple(diags)
        task_code = abt.CodeTask(
            data["tool"], "python", data["python"], tuple(ports), tuple(outs), container, needs, labels, secrets,
        )
        return _check_task_result(task_code, doc.span)
    env = _elab_env(data.get("env"), path, diags)
    stages: list[abt.Stage] = []
    for stg in data.get("stage") or ():
        sspan = syntax.span_of(stg, path)
        match stg:
            case {"input": str(in_port), "as": str(as_tmpl)}:
                at, td = syntax.parse_str_template(as_tmpl, sspan)
                diags.extend(td)
                if at is not None:
                    stages.append(abt.StageInput(in_port, at, bool(stg.get("writable", False))))
            case {"text": str(text_tmpl), "as": str(as_tmpl)}:
                nt, nd = syntax.parse_str_template(as_tmpl, sspan)
                ct, cd = syntax.parse_str_template(text_tmpl, sspan)
                diags.extend(nd + cd)
                if nt is not None and ct is not None:
                    stages.append(abt.StageText(nt, ct))
            case {"data": str(data_port), "as": str(as_tmpl)}:
                at, td = syntax.parse_str_template(as_tmpl, sspan)
                diags.extend(td)
                if at is not None:
                    stages.append(abt.StageData(data_port, at))
            case _:
                _err(
                    diags,
                    diagnostics.Code.E102,
                    "Stage needs `input:`+`as:`, `text:`+`as:`, or `data:`+`as:`",
                    "Complete stage.",
                    sspan,
                )
    if diags:
        return None, tuple(diags)
    stdout_t, sd = syntax.parse_str_template(data["stdout"], doc.span) if "stdout" in data else (None, ())
    stderr_t, ed = syntax.parse_str_template(data["stderr"], doc.span) if "stderr" in data else (None, ())
    if sd or ed:
        return None, sd + ed
    stdin_ref: abt.PortRef | None = None
    if "stdin" in data:
        p_part, sep, f_part = data["stdin"].partition(".")
        stdin_ref = abt.PortRef(p_part, f_part if sep else None)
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
        script_args: tuple[abt.Word, ...] = ()
        if "args" in data:
            parsed_args, ad = syntax.parse_cmd_template(data["args"], pts, doc.span)
            if ad or parsed_args is None:
                return None, ad
            script_args = parsed_args
        task_s = abt.ScriptTask(
            data["tool"], tuple(ports), tuple(outs), body_s, interp, container, env, tuple(stages), needs, labels,
            script_args, stdin_ref, stdout_t, stderr_t, secrets,
        )
        return _check_task_result(task_s, doc.span)

    if "args" in data:
        return None, (
            syntax.diag_err(
                diagnostics.Code.E102,
                "`args:` is only valid alongside `script:`",
                "Pass arguments directly in `command:` or `entrypoint:`, or use `script:`.",
                doc.span,
            ),
        )
    raw_cmd = data["command"] if "command" in data else data["entrypoint"]
    words, wd = syntax.parse_cmd_template(raw_cmd, pts, doc.span)
    if wd or words is None:
        return None, wd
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
    task = abt.ExecTask(
        data["tool"],
        tuple(ports),
        tuple(outs),
        exec_cmd,
        stdin_ref,
        stdout_t,
        stderr_t,
        env,
        tuple(stages),
        needs,
        labels,
        secrets,
    )
    return _check_task_result(task, doc.span)


type _Narrowed = tuple[str, str, types.Type]


def _resolve_ref(
    val: Any,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    diags: list[diagnostics.Diagnostic],
    narrowed: _Narrowed | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    if not (isinstance(val, TaggedScalar) and syntax.tag_of(val) == "!*"):
        return None, None
    ref = str(val.value)
    segs = ref.split(".")
    if narrowed is not None and segs[:len(msegs := narrowed[0].split("."))] == msegs:
        expr: abt.Expr = abt.Var(narrowed[1])
        cur: types.Type = narrowed[2]
        tail = segs[len(msegs):]
    elif segs[0] not in env:
        _err(diags, diagnostics.Code.E201, f"Unbound `!* {ref}`", f"Bind `{segs[0]}` first.", span)
        return None, None
    else:
        expr = abt.Var(segs[0])
        cur = env[segs[0]]
        tail = segs[1:]
    for fld in tail:
        if project_output_type(cur, fld) is None:
            _err(diags, diagnostics.Code.E203, f"Unknown field {fld!r} on {cur}", "Check Record fields.", span)
            return None, None
        expr, cur = _project_expr(expr, cur, fld, [0])
    return expr, cur


def _contains_ref_tag(raw: Any) -> bool:
    match raw:
        case TaggedScalar() if syntax.tag_of(raw) == "!*":
            return True
        case list():
            return any(_contains_ref_tag(it) for it in raw)
        case dict():
            return any(_contains_ref_tag(v) for v in raw.values())
        case _:
            return False


def _as_written(raw: Any) -> Any:
    """`raw` without its `!ii` tag, if it has one."""
    if isinstance(raw, TaggedScalar) and syntax.tag_of(raw) == "!ii":
        return syntax.ii_literal(raw)
    return raw


def _elab_val(
    raw: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    diags: list[diagnostics.Diagnostic],
    narrowed: _Narrowed | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    raw = _as_written(raw)
    if isinstance(raw, TaggedScalar) and syntax.tag_of(raw) == "!*":
        expr, act = _resolve_ref(raw, span, env, diags, narrowed)
        if expr is None or act is None or expected is None:
            return expr, act
        coerced, cd = coerce_expr(expr, act, expected, span)
        diags.extend(cd)
        return (coerced, expected) if coerced is not None else (None, None)
    if _contains_ref_tag(raw):
        return _elab_compound_val(raw, expected, span, env, diags, narrowed)
    if expected is not None:
        le, ld = check_yaml_literal(raw, expected, span)
        diags.extend(ld)
        return (le, expected) if le is not None else (None, None)
    if (sv := _scalar_val(raw)) is not None:
        return abt.Lit(sv[0], sv[1]), sv[1]
    _err(diags, diagnostics.Code.E203, "Literal needs a type context", "Provide expected type.", span)
    return None, None


def _elab_or_none(
    raw: Any,
    expected: types.Type,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    narrowed: _Narrowed | None = None,
) -> abt.Expr | None:
    """`raw` elaborated against `expected`, or None when it does not match."""
    probe: list[diagnostics.Diagnostic] = []
    expr, _ = _elab_val(raw, expected, span, env, probe, narrowed)
    return None if probe else expr


def _elab_compound_val(
    raw: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    diags: list[diagnostics.Diagnostic],
    narrowed: _Narrowed | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    start = len(diags)
    match expected:
        case types.SumT() if types.is_opt(expected):
            ie, _ = _elab_val(raw, expected.arms["Some"], span, env, diags, narrowed)
            return (abt.InjExpr("Some", ie, expected), expected) if ie is not None else (None, None)
        case types.ListT(elem) if isinstance(raw, list):
            items: list[abt.Expr] = []
            for idx, it in enumerate(raw):
                ie, _ = _elab_val(it, elem, syntax.span_of(raw, span.path, idx), env, diags, narrowed)
                if ie is not None:
                    items.append(ie)
            return (abt.ListExpr(tuple(items), elem), expected) if len(diags) == start else (None, None)
        case types.RecordT(rec_items) if isinstance(raw, dict):
            expected_keys = set(expected.fields)
            for ek in raw:
                if ek not in expected_keys:
                    _err(diags, diagnostics.Code.E203, f"Unexpected record field {ek!r}", "Remove unknown field.", span)
            fields: list[tuple[str, abt.Expr]] = []
            for fn, ft in rec_items:
                if fn not in raw:
                    _err(diags, diagnostics.Code.E203, f"Missing field {fn!r}", f"Add `{fn}`.", span)
                else:
                    f_pair = _elab_val(raw[fn], ft, syntax.span_of(raw, span.path, fn), env, diags, narrowed)
                    if f_pair[0] is not None:
                        fields.append((fn, f_pair[0]))
            return (abt.RecordExpr(tuple(fields)), expected) if len(diags) == start else (None, None)
        case types.SumT() if syntax.is_union_sum(expected):
            picked: tuple[str, abt.Expr] | diagnostics.Diagnostic = syntax.union_arm(
                raw, expected, lambda item, arm: _elab_or_none(item, arm, span, env, narrowed), span
            )
            if isinstance(picked, diagnostics.Diagnostic):
                diags.append(picked)
                return None, None
            return abt.InjExpr(picked[0], picked[1], expected), expected
        case types.SumT() if isinstance(raw, dict) and len(raw) == 1:
            tag, payload = next(iter(raw.items()))
            if isinstance(tag, str) and tag in expected.arms:
                tag_span = syntax.span_of(raw, span.path, tag)
                pe, _ = _elab_val(payload, expected.arms[tag], tag_span, env, diags, narrowed)
                return (abt.InjExpr(tag, pe, expected), expected) if pe is not None else (None, None)
        case None if isinstance(raw, dict):
            inferred_fields: list[tuple[str, abt.Expr, types.Type]] = []
            for fk, fv in raw.items():
                field_e, field_t = _elab_val(fv, None, syntax.span_of(raw, span.path, fk), env, diags, narrowed)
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


def _target_of(
    run: Any, span: diagnostics.SourceSpan, path: str, resolver: syntax.ToolResolver, diags: list[diagnostics.Diagnostic]
) -> tuple[abt.Task | abt.Workflow | None, str]:
    """What a `run:` names, with the name its messages use: a reference, or a document written in place."""
    if isinstance(run, str):
        target, rd = resolver.resolve(run, span)
        diags.extend(rd)
        return target, run
    if "tool" in run:
        target, rd = elaborate_tool(ToolWicDoc(run, path, syntax.span_of(run, path)))
    else:
        target, rd = elaborate_workflow(WorkflowWicDoc(run, path, syntax.span_of(run, path)), resolver)
    diags.extend(rd)
    return target, target.name if target is not None else "run"


def _result_type(target: abt.Task | abt.Workflow) -> types.RecordT:
    if isinstance(target, abt.Workflow):
        return types.RecordT(statics.check_workflow(target).output_types)
    return types.RecordT({o.name: o.typ for o in target.outputs})


@dataclass
class _InferState:
    """Mutable elaboration scope shared by edge inference, converter synthesis, and input promotion."""

    workflow_name: str
    policy: infer.InferencePolicy
    promote_unbound: bool
    inputs: list[abt.PortDecl]
    env: dict[str, types.Type]
    used: set[str]
    bindings: list[abt.Binding]
    step_producers: list[infer.Producer]
    input_producers: list[infer.Producer]
    alias_origin: dict[str, tuple[tuple[str, str], types.Type, str]]
    step_types: dict[str, types.Type]
    superseded: set[tuple[str, str]]
    counter: list[int]
    conv_counter: int = 0


def _coerce_for_infer(expr: abt.Expr, actual: types.Type, expected: types.Type) -> abt.Expr | None:
    coerced, diags = coerce_expr(expr, actual, expected)
    return coerced if not diags else None


def _canonical_key(
    expr: abt.Expr,
    alias_origin: Mapping[str, tuple[tuple[str, str], types.Type, str]],
) -> tuple[str, str] | None:
    """Resolve an expression through wrappers and whole-step aliases to `(producer_var, port_name)`."""
    match expr:
        case abt.WidenExpr(inner, _) | abt.BoxExpr(inner) | abt.UnboxExpr(inner, _):
            return _canonical_key(inner, alias_origin)
        case abt.InjExpr("Some", inner, _):
            return _canonical_key(inner, alias_origin)
        case abt.Var(name):
            if name in alias_origin:
                return alias_origin[name][0]
            return (name, "") if name.startswith("_step_") else None
        case abt.FieldExpr(inner, fname):
            base = _canonical_key(inner, alias_origin)
            if base is not None and base[1] == "":
                return (base[0], fname)
            return None
        case _:
            return None


def _expr_canonical_origin(
    expr: abt.Expr,
    alias_origin: Mapping[str, tuple[tuple[str, str], types.Type, str]],
    step_types: Mapping[str, types.Type],
) -> tuple[tuple[str, str], types.Type, str] | None:
    key = _canonical_key(expr, alias_origin)
    if key is None:
        return None
    sbind, fname = key
    if not fname:
        if isinstance(expr, abt.Var) and expr.name in alias_origin:
            return alias_origin[expr.name]
        if sbind in step_types:
            return key, step_types[sbind], sbind.removeprefix("_step_")
        return None
    if sbind in step_types:
        ft = project_output_type(step_types[sbind], fname)
        if ft is not None:
            return key, ft, f"{sbind.removeprefix('_step_')}.{fname}"
    return None


def _projected_expr_pure(target: abt.Expr, step_t: types.Type, port: str, tag: str) -> tuple[abt.Expr, types.Type]:
    match step_t:
        case types.RecordT() as rec:
            return abt.FieldExpr(target, port), rec.fields[port]
        case types.ListT(inner):
            binder = f"_i_{tag}"
            sub_e, sub_t = _projected_expr_pure(abt.Var(binder), inner, port, f"{tag}_l")
            return abt.MapExpr(binder, sub_e, target), types.ListT(sub_t)
        case types.SumT() as opt if types.is_opt(opt):
            binder = f"_s_{tag}"
            sub_e, sub_t = _projected_expr_pure(abt.Var(binder), opt.arms["Some"], port, f"{tag}_o")
            res_t = types.opt_t(sub_t)
            arms = (
                abt.CaseArm("Some", binder, abt.InjExpr("Some", sub_e, res_t)),
                abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), res_t)),
            )
            return abt.CaseExpr(target, arms), res_t
        case _:
            raise AssertionError(f"Unreachable projection type: {step_t}")


def _unwrap_record_fields(step_t: types.Type) -> tuple[str, ...] | None:
    cur = step_t
    while True:
        if isinstance(cur, types.RecordT):
            return tuple(k for k, _ in cur.items)
        if isinstance(cur, types.ListT):
            cur = cur.elem
        elif types.is_opt(cur):
            cur = cur.arms["Some"]
        else:
            return None


def _build_step_producer(
    sname: str,
    sbind: str,
    bt: types.Type,
    out_aliases: Mapping[str, str],
    *,
    synthesized: bool = False,
) -> infer.Producer:
    fields = _unwrap_record_fields(bt)
    outs: list[infer.OutputPort] = []
    if fields:
        for fname in fields:
            pt = project_output_type(bt, fname)
            if pt is None:
                continue
            if fname in out_aliases:
                expr: abt.Expr = abt.Var(out_aliases[fname])
            else:
                expr, _ = _projected_expr_pure(abt.Var(sbind), bt, fname, f"{sname}_{fname}")
            outs.append(infer.OutputPort(fname, pt, expr, (sbind, fname), f"{sname}.{fname}"))
    else:
        expr = abt.Var(out_aliases[""]) if "" in out_aliases else abt.Var(sbind)
        outs.append(infer.OutputPort(sname, bt, expr, (sbind, ""), sname))
    return infer.Producer(sbind, tuple(outs), synthesized=synthesized)


def _synthesize_converter(
    conv: infer.ConverterMatch,
    state: _InferState,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> tuple[str, abt.Expr, types.Type, str]:
    """Emit a synthesized depth-1 converter binding immediately before the current step."""
    state.conv_counter += 1
    cname = f"_conv_{state.conv_counter}_{conv.target.name}"
    cbind = f"_step_{cname}"
    matched_by_name = {port.name: match for port, match in conv.input_matches}
    cargs: list[tuple[str, abt.Expr]] = []
    inferred_conv_ports: set[str] = set()
    for port in conv.target.inputs:
        if port.name in matched_by_name:
            cmatch = matched_by_name[port.name]
            cargs.append((port.name, cmatch.expr))
            inferred_conv_ports.add(port.name)
            diag = infer.make_guess_diagnostic(
                state.workflow_name,
                cname,
                port.name,
                cmatch.port.label,
                others=len(cmatch.alternatives),
                bare_scalar_fallback=cmatch.bare_scalar_fallback,
                strict=state.policy.strict,
                span=span,
            )
            if diag is not None:
                diags.append(diag)
        elif port.default is not None:
            cargs.append((port.name, abt.Lit(port.default, port.typ)))
        elif types.is_opt(port.typ):
            cargs.append((port.name, abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), port.typ)))

    c_expr = abt.CallExpr(conv.target, tuple(cargs))
    c_type = _result_type(conv.target)
    c_origin = infer.StepOrigin(span, frozenset(inferred_conv_ports), synthesized=True)
    state.bindings.append(abt.Binding(cbind, c_expr, abt.StepMeta(cname, origin=c_origin)))
    state.env[cbind] = c_type
    state.step_types[cbind] = c_type
    state.step_producers.append(_build_step_producer(cname, cbind, c_type, {}, synthesized=True))
    out_expr = abt.FieldExpr(abt.Var(cbind), conv.output_port)
    return cbind, out_expr, conv.output_type, f"{cname}.{conv.output_port}"


def _call(
    target: abt.Task | abt.Workflow,
    ref: str,
    in_map: Mapping[str, Any],
    items: frozenset[str],
    env: Mapping[str, types.Type],
    path: str,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
    *,
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
    narrowed: _Narrowed | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    """Call `target` with `in:`, `each:` items, edge inference, defaults, or promoted workflow inputs."""
    err_start = sum(1 for d in diags if d.severity is diagnostics.Severity.ERROR)
    bargs: list[tuple[str, abt.Expr]] = []
    writes_into = conventions.writable_output_dir_ports(target)
    edge_records: list[infer.EdgeRecord] = []

    item_producers: list[infer.Producer] = [
        infer.Producer(
            item_name,
            (infer.OutputPort(item_name, env[item_name], abt.Var(item_name), (item_name, ""), item_name),),
        )
        for item_name in sorted(items)
        if item_name in env
    ]

    for p in target.inputs:
        if p.name in in_map and p.name in items:
            _err(diags, diagnostics.Code.E202, f"Port {p.name!r} gets an item and an `in:` value",
                 f"Rename the item or drop `in: {p.name}`.", syntax.span_of(in_map, path, p.name))
        elif p.name in writes_into and isinstance(p.typ, types.DirT) and isinstance(
            folder := _as_written(in_map.get(p.name)), str
        ):
            bargs.append((p.name, abt.Lit(abt.DirVal(folder, (), p.typ.fmt), p.typ)))
        elif p.name in in_map:
            pspan = syntax.span_of(in_map, path, p.name)
            ae, _ = _elab_val(in_map[p.name], p.typ, pspan, env, diags, narrowed)
            if ae is not None:
                bargs.append((p.name, ae))
                if infer_state is not None:
                    origin_info = _expr_canonical_origin(ae, infer_state.alias_origin, infer_state.step_types)
                    if origin_info is not None:
                        edge_records.append(
                            infer.EdgeRecord(p.name, p.typ, origin_info[0],
                                             origin_info[1], origin_info[2], False, pspan)
                        )
        elif p.name in items:
            coerced, cd = coerce_expr(abt.Var(p.name), env[p.name], p.typ, span)
            diags.extend(cd)
            if coerced is not None:
                bargs.append((p.name, coerced))
                edge_records.append(
                    infer.EdgeRecord(p.name, p.typ, (p.name, ""), env[p.name], p.name, False, span)
                )
        elif p.default is not None:
            bargs.append((p.name, abt.Lit(p.default, p.typ)))
        elif types.is_opt(p.typ) and isinstance(p.typ, types.SumT):
            bargs.append((p.name, abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), p.typ)))
        else:
            wired = False
            if infer_state is not None and not infer_state.policy.disabled:
                outer_producers = [*reversed(infer_state.step_producers), *infer_state.input_producers]
                all_producers = [*item_producers, *outer_producers]
                sup = frozenset(infer_state.superseded)
                cand = infer.find_candidate(all_producers, p.name, p.typ, _coerce_for_infer, superseded=sup)
                if cand is not None:
                    bargs.append((p.name, cand.expr))
                    if inferred_ports is not None:
                        inferred_ports.add(p.name)
                    edge_records.append(
                        infer.EdgeRecord(p.name, p.typ, cand.port.canonical_key,
                                         cand.port.typ, cand.port.label, True, span)
                    )
                    guess = infer.make_guess_diagnostic(
                        infer_state.workflow_name,
                        step_name or ref,
                        p.name,
                        cand.port.label,
                        others=len(cand.alternatives),
                        bare_scalar_fallback=cand.bare_scalar_fallback,
                        strict=infer_state.policy.strict,
                        span=span,
                    )
                    if guess is not None:
                        diags.append(guess)
                    wired = True
                elif (
                    conv := infer.find_converter(
                        outer_producers, p.name, p.typ, infer_state.policy, _coerce_for_infer, superseded=sup
                    )
                ) is not None:
                    cbind, out_e, out_t, out_label = _synthesize_converter(conv, infer_state, span, diags)
                    coerced_out = _coerce_for_infer(out_e, out_t, p.typ)
                    if coerced_out is not None:
                        bargs.append((p.name, coerced_out))
                        if inferred_ports is not None:
                            inferred_ports.add(p.name)
                        edge_records.append(
                            infer.EdgeRecord(p.name, p.typ, (cbind, conv.output_port), out_t, out_label, True, span)
                        )
                        guess = infer.make_guess_diagnostic(
                            infer_state.workflow_name,
                            step_name or ref,
                            p.name,
                            out_label,
                            others=conv.extra_converters,
                            bare_scalar_fallback=False,
                            strict=infer_state.policy.strict,
                            span=span,
                        )
                        if guess is not None:
                            diags.append(guess)
                        wired = True
            if not wired:
                if infer_state is not None and infer_state.promote_unbound:
                    if p.name in infer_state.used:
                        _err(
                            diags,
                            diagnostics.Code.E202,
                            f"Workflow {infer_state.workflow_name!r} has two inputs named {p.name!r} "
                            "(a port two steps leave unbound, or one a declared input already has)",
                            "Say which with `inputs=`, or bind the port on one of the steps.",
                            span,
                        )
                    else:
                        infer_state.inputs.append(abt.PortDecl(p.name, p.typ))
                        infer_state.env[p.name] = p.typ
                        infer_state.used.add(p.name)
                        infer_state.alias_origin[p.name] = ((p.name, ""), p.typ, p.name)
                        bargs.append((p.name, abt.Var(p.name)))
                else:
                    _err(diags, diagnostics.Code.E204,
                         f"Missing input {p.name!r} for {ref!r}", f"Pass `{p.name}`.", span)

    if infer_state is not None and edge_records:
        infer.check_duplicate_sinks(infer_state.workflow_name, step_name or ref, edge_records, span, diags)
    if sum(1 for d in diags if d.severity is diagnostics.Severity.ERROR) != err_start:
        return None, None
    return abt.CallExpr(target, tuple(bargs)), _result_type(target)


def _check_in_keys(
    in_map: Mapping[str, Any],
    targets: Sequence[abt.Task | abt.Workflow],
    path: str,
    diags: list[diagnostics.Diagnostic],
) -> None:
    """Each `in:` key is a port of something the step runs."""
    known = {p.name for target in targets for p in target.inputs}
    for key in in_map:
        if key not in known:
            _err(diags, diagnostics.Code.E203, f"Unknown input {key!r}", f"Allowed: {', '.join(sorted(known))}.",
                 syntax.span_of(in_map, path, key))


@dataclass(frozen=True, slots=True)
class _Branch:
    """A `match` case or a `choose` branch: what it runs, else the value it gives (null for nothing)."""

    run: Any
    value: Any
    span: diagnostics.SourceSpan
    env: Mapping[str, types.Type]
    narrowed: _Narrowed | None = None


def _branch(
    body: Any,
    span: diagnostics.SourceSpan,
    env: Mapping[str, types.Type],
    narrowed: _Narrowed | None = None,
) -> _Branch:
    if isinstance(body, dict) and "run" in body:
        return _Branch(body["run"], None, span, env, narrowed)
    return _Branch(None, body, span, env, narrowed)


def _elab_branches(
    branches: Sequence[_Branch],
    in_map: Mapping[str, Any],
    items: frozenset[str],
    path: str,
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    *,
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
) -> tuple[list[abt.Expr], types.Type] | None:
    """Every branch at one type: the runs first, then the values; a null branch makes the result optional."""
    err_start = sum(1 for d in diags if d.severity is diagnostics.Severity.ERROR)
    exprs: list[abt.Expr | None] = [None] * len(branches)
    arm_t: types.Type | None = None
    targets: list[abt.Task | abt.Workflow] = []
    for idx, br in enumerate(branches):
        if br.run is None:
            continue
        target, ref = _target_of(br.run, br.span, path, resolver, diags)
        if target is None:
            continue
        targets.append(target)
        br_infer = infer_state
        if infer_state is not None and br.narrowed is not None:
            mpath, nb, nt = br.narrowed
            port_name = mpath.rsplit(".", 1)[-1]
            prod = infer.Producer(nb, (infer.OutputPort(port_name, nt, abt.Var(nb), (mpath, ""), mpath),))
            br_infer = replace(infer_state, step_producers=[prod, *infer_state.step_producers])
        exprs[idx], call_t = _call(
            target,
            ref,
            in_map,
            items,
            br.env,
            path,
            br.span,
            diags,
            step_name=step_name,
            infer_state=br_infer,
            inferred_ports=inferred_ports,
            narrowed=br.narrowed,
        )
        arm_t = arm_t or call_t
    if targets or in_map:
        _check_in_keys(in_map, targets, path, diags)
    for idx, br in enumerate(branches):
        if br.run is None and br.value is not None:
            exprs[idx], val_t = _elab_val(br.value, arm_t, br.span, br.env, diags, br.narrowed)
            arm_t = arm_t or val_t
    if sum(1 for d in diags if d.severity is diagnostics.Severity.ERROR) != err_start:
        return None
    if arm_t is None:
        _err(diags, diagnostics.Code.E203, "Every branch is null", "Run a tool or give a value in one branch.",
             branches[0].span)
        return None
    solid = [expr for expr in exprs if expr is not None]
    if len(solid) == len(exprs):
        return solid, arm_t
    res_t = arm_t if types.is_opt(arm_t) else types.opt_t(arm_t)
    out: list[abt.Expr] = []
    for expr in exprs:
        if expr is None:
            out.append(abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), res_t))
        elif res_t != arm_t:
            out.append(abt.InjExpr("Some", expr, res_t))
        else:
            out.append(expr)
    return out, res_t


def _elab_match(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    items: frozenset[str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    *,
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    """In each case that carries a value the matched name means that value; in a bare case it keeps its meaning."""
    mt = step["match"]
    raw_on = mt["on"]
    on_span = syntax.span_of(mt, path, "on")
    if syntax.tag_of(raw_on) != "!*":
        _err(diags, diagnostics.Code.E102, "`match.on` must be a `!*` reference", "Write `on: !* name`.", on_span)
        return None, None
    se, st = _resolve_ref(raw_on, on_span, env, diags)
    if se is None or st is None:
        return None, None
    if not isinstance(st, types.SumT):
        _err(diags, diagnostics.Code.E203, f"`match` needs Sum, got {st}", "Match on Sum/Opt/Enum.",
             syntax.span_of(mt, path))
        return None, None
    matched = str(raw_on.value)
    if "." in matched:
        binder = f"_match_{matched.rsplit('.', 1)[-1]}"
        while binder in env:
            binder += "_"
    else:
        binder = matched
    cases = mt["cases"]
    labels: list[str] = []
    binders: list[str] = []
    branches: list[_Branch] = []
    for raw_lbl, body in cases.items():
        lbl = "Null" if raw_lbl is None else str(raw_lbl)
        arm_env = dict(env)
        arm_binder = "_"
        arm_narrowed: _Narrowed | None = None
        if st.arms.get(lbl, types.UNIT) != types.UNIT:
            arm_binder = binder
            if "." not in matched:
                arm_env[binder] = st.arms[lbl]
            arm_narrowed = (matched, binder, st.arms[lbl])
        labels.append(lbl)
        binders.append(arm_binder)
        branches.append(_branch(body, syntax.span_of(cases, path, raw_lbl), arm_env, arm_narrowed))
    elab = _elab_branches(
        branches,
        step.get("in") or {},
        items,
        path,
        resolver,
        diags,
        step_name=step_name,
        infer_state=infer_state,
        inferred_ports=inferred_ports,
    )
    if elab is None:
        return None, None
    exprs, arm_t = elab
    arms = tuple(abt.CaseArm(lbl, arm_binder, e) for lbl, arm_binder, e in zip(labels, binders, exprs))
    return abt.CaseExpr(se, arms), arm_t


def _elab_choose(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    items: frozenset[str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    *,
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    ch = step["choose"]
    preds: list[abt.Pred] = []
    pred_ok = True
    branches: list[_Branch] = []
    for raw_arm in ch[:-1]:
        match raw_arm:
            case {"when": str(when_s), "run": run_target}:
                pred, pd = syntax.parse_pred(when_s, env, syntax.span_of(raw_arm, path, "when"))
                diags.extend(pd)
                if pred is not None:
                    preds.append(pred)
                else:
                    pred_ok = False
                branches.append(_Branch(run_target, None, syntax.span_of(raw_arm, path), env))
            case {"when": str(when_s)}:
                pred, pd = syntax.parse_pred(when_s, env, syntax.span_of(raw_arm, path, "when"))
                diags.extend(pd)
                if pred is not None:
                    preds.append(pred)
                else:
                    pred_ok = False
                branches.append(_Branch(None, raw_arm.get("then"), syntax.span_of(raw_arm, path, "then"), env))
            case _:
                pred_ok = False
    default_arm = ch[-1]
    branches.append(_branch(default_arm.get("else"), syntax.span_of(default_arm, path, "else"), env))
    elab = _elab_branches(
        branches,
        step.get("in") or {},
        items,
        path,
        resolver,
        diags,
        step_name=step_name,
        infer_state=infer_state,
        inferred_ports=inferred_ports,
    )
    if elab is None or not pred_ok:
        return None, None
    exprs, arm_t = elab
    taken = tuple(abt.ChooseBranch(pred, e) for pred, e in zip(preds, exprs))
    return abt.ChooseExpr(taken, exprs[-1]), arm_t


def _elab_step_body(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    items: frozenset[str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    span: diagnostics.SourceSpan | None = None,
    *,
    counter: list[int],
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    sspan = span if span is not None and getattr(step, "lc", None) is None else syntax.span_of(step, path)
    if "run" in step:
        target, ref = _target_of(step["run"], sspan, path, resolver, diags)
        if target is None:
            return None, None
        in_map = step.get("in") or {}
        _check_in_keys(in_map, [target], path, diags)
        return _call(
            target,
            ref,
            in_map,
            items,
            env,
            path,
            sspan,
            diags,
            step_name=step_name,
            infer_state=infer_state,
            inferred_ports=inferred_ports,
        )
    if "pipe" in step:
        pipe_raw: WorkflowDict = {"workflow": step_name or "pipe", "steps": step["pipe"]}
        pipe_doc = WorkflowWicDoc(pipe_raw, path, sspan)
        sub_policy = infer_state.policy if infer_state is not None else None
        target, rd = elaborate_workflow(
            pipe_doc,
            resolver,
            policy=sub_policy,
            promote_unbound=True,
            derive_outputs=True,
        )
        diags.extend(rd)
        if target is None:
            return None, None
        in_map = step.get("in") or {}
        _check_in_keys(in_map, [target], path, diags)
        return _call(
            target,
            target.name,
            in_map,
            items,
            env,
            path,
            sspan,
            diags,
            step_name=step_name,
            infer_state=infer_state,
            inferred_ports=inferred_ports,
        )
    if "match" in step:
        return _elab_match(
            step, path, env, items, resolver, diags,
            step_name=step_name, infer_state=infer_state, inferred_ports=inferred_ports,
        )
    if "choose" in step:
        return _elab_choose(
            step, path, env, items, resolver, diags,
            step_name=step_name, infer_state=infer_state, inferred_ports=inferred_ports,
        )
    return _elab_collection_or_dyn_step(step, path, env, sspan, counter, diags)


def _elab_collection_or_dyn_step(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    sspan: diagnostics.SourceSpan,
    counter: list[int],
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if "in" in step:
        _err(
            diags,
            diagnostics.Code.E102,
            "`in:` is not allowed on collection or dynamic steps",
            "Pass inputs directly in the step's operator fields.",
            syntax.span_of(step, path, "in"),
        )
        return None, None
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

    if "drop_nulls" in step:
        dspan = syntax.span_of(step, path, "drop_nulls")
        de, dt = _elab_val(step["drop_nulls"], None, dspan, env, diags)
        if de is None or dt is None:
            return None, None
        match dt:
            case types.ListT(elem) if (inner := types.opt_elem(elem)) is not None:
                return _drop_nulls(de, inner, counter), types.ListT(inner)
        _err(diags, diagnostics.Code.E203,
             f"`drop_nulls` requires List(Opt(T)), got {dt}", "Pass a List(Opt(...)) value.", dspan)
        return None, None

    if "product" in step:
        raw_items = step["product"]
        kspan = syntax.span_of(step, path, "product")
        exprs: list[abt.Expr] = []
        elem_types: list[types.Type] = []
        for idx, item in enumerate(raw_items):
            ispan = syntax.span_of(raw_items, path, idx)
            ie, it = _elab_val(item, None, ispan, env, diags)
            if ie is None or it is None:
                return None, None
            if not isinstance(it, types.ListT):
                _err(diags, diagnostics.Code.E203,
                     f"`product` requires List operands, got {it}", "Pass List values.", ispan)
                return None, None
            exprs.append(ie)
            elem_types.append(it.elem)
        if not exprs:
            _err(diags, diagnostics.Code.E102,
                 "`product` requires at least one List", "Provide one or more Lists.", kspan)
            return None, None
        rec_t = types.RecordT({f"_{i}": t for i, t in enumerate(elem_types)})
        return abt.ProductExpr(tuple(exprs)), types.ListT(rec_t)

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


def _subst_zip_pred(pred: abt.Pred, aliases: Mapping[str, tuple[str, str]]) -> abt.Pred:
    if not aliases:
        return pred
    match pred:
        case abt.PLit():
            return pred
        case abt.PVar(name) if name in aliases:
            zvar, fld = aliases[name]
            return abt.PField(abt.PVar(zvar), fld)
        case abt.PVar():
            return pred
        case abt.PField(target, fld):
            return abt.PField(_subst_zip_pred(target, aliases), fld)
        case abt.PIndex(target, idx):
            return abt.PIndex(_subst_zip_pred(target, aliases), _subst_zip_pred(idx, aliases))
        case abt.PLen(target):
            return abt.PLen(_subst_zip_pred(target, aliases))
        case abt.PHas(target, key):
            return abt.PHas(_subst_zip_pred(target, aliases), _subst_zip_pred(key, aliases))
        case abt.PNot(inner):
            return abt.PNot(_subst_zip_pred(inner, aliases))
        case abt.PAnd(left, right):
            return abt.PAnd(_subst_zip_pred(left, aliases), _subst_zip_pred(right, aliases))
        case abt.POr(left, right):
            return abt.POr(_subst_zip_pred(left, aliases), _subst_zip_pred(right, aliases))
        case abt.PCmp(op, left, right):
            return abt.PCmp(op, _subst_zip_pred(left, aliases), _subst_zip_pred(right, aliases))
        case abt.PIsTag(target, label):
            return abt.PIsTag(_subst_zip_pred(target, aliases), label)
        case _:
            assert_never(pred)


def _subst_zip_expr(expr: abt.Expr, aliases: Mapping[str, tuple[str, str]]) -> abt.Expr:
    """Read each side-by-side item as its field of the zipped record, except where a binder shadows it."""
    if not aliases:
        return expr
    match expr:
        case abt.Lit():
            return expr
        case abt.Var(name) if name in aliases:
            zvar, fld = aliases[name]
            return abt.FieldExpr(abt.Var(zvar), fld)
        case abt.Var():
            return expr
        case abt.RecordExpr(items):
            return abt.RecordExpr(tuple((k, _subst_zip_expr(v, aliases)) for k, v in items))
        case abt.FieldExpr(target, fld):
            return abt.FieldExpr(_subst_zip_expr(target, aliases), fld)
        case abt.ListExpr(items, elem_t):
            return abt.ListExpr(tuple(_subst_zip_expr(it, aliases) for it in items), elem_t)
        case abt.InjExpr(label, payload, sum_t):
            return abt.InjExpr(label, _subst_zip_expr(payload, aliases), sum_t)
        case abt.WidenExpr(inner, to_t):
            return abt.WidenExpr(_subst_zip_expr(inner, aliases), to_t)
        case abt.BoxExpr(inner):
            return abt.BoxExpr(_subst_zip_expr(inner, aliases))
        case abt.UnboxExpr(inner, to_t):
            return abt.UnboxExpr(_subst_zip_expr(inner, aliases), to_t)
        case abt.CallExpr(target, args):
            return abt.CallExpr(target, tuple((k, _subst_zip_expr(v, aliases)) for k, v in args))
        case abt.CaseExpr(scrut, arms):
            return abt.CaseExpr(
                _subst_zip_expr(scrut, aliases),
                tuple(
                    abt.CaseArm(
                        arm.label,
                        arm.binder,
                        _subst_zip_expr(arm.body, {k: v for k, v in aliases.items() if k != arm.binder}),
                    )
                    for arm in arms
                ),
            )
        case abt.GuardExpr(pred, body):
            return abt.GuardExpr(_subst_zip_pred(pred, aliases), _subst_zip_expr(body, aliases))
        case abt.ChooseExpr(branches, default):
            return abt.ChooseExpr(
                tuple(
                    abt.ChooseBranch(_subst_zip_pred(br.pred, aliases), _subst_zip_expr(br.body, aliases))
                    for br in branches
                ),
                _subst_zip_expr(default, aliases),
            )
        case abt.TolerateExpr(codes, body):
            return abt.TolerateExpr(codes, _subst_zip_expr(body, aliases))
        case abt.AfterExpr(deps, body):
            return abt.AfterExpr(deps, _subst_zip_expr(body, aliases))
        case abt.MapExpr(binder, body, over):
            sub_aliases = {k: v for k, v in aliases.items() if k != binder}
            return abt.MapExpr(binder, _subst_zip_expr(body, sub_aliases), _subst_zip_expr(over, aliases))
        case abt.ZipExpr(lists):
            return abt.ZipExpr(tuple(_subst_zip_expr(it, aliases) for it in lists))
        case abt.ProductExpr(lists):
            return abt.ProductExpr(tuple(_subst_zip_expr(it, aliases) for it in lists))
        case abt.FlattenExpr(inner):
            return abt.FlattenExpr(_subst_zip_expr(inner, aliases))
        case abt.GroupByExpr(inner, key):
            return abt.GroupByExpr(_subst_zip_expr(inner, aliases), key)
        case abt.JoinExpr(left, right, lk, rk):
            return abt.JoinExpr(_subst_zip_expr(left, aliases), _subst_zip_expr(right, aliases), lk, rk)
        case abt.LoopExpr(init, max_iters, binder, until, body):
            sub_aliases = {k: v for k, v in aliases.items() if k != binder}
            return abt.LoopExpr(
                _subst_zip_expr(init, aliases),
                max_iters,
                binder,
                _subst_zip_pred(until, sub_aliases),
                _subst_zip_expr(body, sub_aliases),
            )
        case _:
            assert_never(expr)


@dataclass(frozen=True, slots=True)
class _Loop:
    """One `each:` level: the list it walks, the kernel name of its item, and how side-by-side names read it."""

    over: abt.Expr
    binder: str
    aliases: Mapping[str, tuple[str, str]]


def _drop_nulls(over: abt.Expr, inner_t: types.Type, counter: list[int]) -> abt.Expr:
    c = counter[0]
    counter[0] += 1
    arms = (
        abt.CaseArm("Some", f"_v{c}", abt.ListExpr((abt.Var(f"_v{c}"),), inner_t)),
        abt.CaseArm("Null", "_", abt.ListExpr((), inner_t)),
    )
    return abt.FlattenExpr(abt.MapExpr(f"_o{c}", abt.CaseExpr(abt.Var(f"_o{c}"), arms), over))


def _elab_each(
    block: EachDict | None,
    path: str,
    env: dict[str, types.Type],
    counter: list[int],
    diags: list[diagnostics.Diagnostic],
) -> tuple[list[_Loop], frozenset[str]] | None:
    """The loops of an `each:` block, outermost first; `env` gains each item under its own name."""
    loops: list[_Loop] = []
    names: set[str] = set()
    while block is not None:
        bspan = syntax.span_of(block, path)
        level = [(name, ref) for name, ref in block.items() if name not in ("drop_nulls", "each")]
        overs: list[abt.Expr] = []
        elems: dict[str, types.Type] = {}
        for name, ref in level:
            nspan = syntax.span_of(block, path, name)
            if name in names:
                _err(diags, diagnostics.Code.E202, f"Duplicate item name {name!r}", "Name each item once.", nspan)
                return None
            names.add(name)
            oe, ot = _resolve_ref(ref, nspan, env, diags)
            if oe is None or ot is None:
                if not isinstance(ref, TaggedScalar):
                    _err(diags, diagnostics.Code.E203, f"Item {name!r} needs a `!*` list", "Write `!* list`.", nspan)
                return None
            if not isinstance(ot, types.ListT):
                _err(diags, diagnostics.Code.E203, f"`each` needs a List, got {ot}", "Pass a List.", nspan)
                return None
            overs.append(oe)
            elems[name] = ot.elem
        if not overs:
            _err(diags, diagnostics.Code.E102, "`each:` names no list", "Name an item and its list.", bspan)
            return None
        if block.get("drop_nulls"):
            name = level[0][0]
            elem = elems[name]
            if (opt_inner := types.opt_elem(elem)) is None:
                _err(diags, diagnostics.Code.E203, f"`drop_nulls` needs List(Opt(T)), got List({elem})",
                     "Use List(Opt(...)).", bspan)
                return None
            elems[name] = opt_inner
            loops.append(_Loop(_drop_nulls(overs[0], elems[name], counter), name, {}))
        elif len(overs) == 1:
            loops.append(_Loop(overs[0], level[0][0], {}))
        else:
            zvar = f"_z{counter[0]}"
            counter[0] += 1
            aliases = {name: (zvar, f"_{idx}") for idx, (name, _) in enumerate(level)}
            loops.append(_Loop(abt.ZipExpr(tuple(overs)), zvar, aliases))
        env.update(elems)
        block = block.get("each")
    return loops, frozenset(names)


def _wrap_modifiers(
    be: abt.Expr,
    bt: types.Type,
    wp: abt.Pred | None,
    raw_fail: Any,
    diags: list[diagnostics.Diagnostic],
    span: diagnostics.SourceSpan | None,
) -> tuple[abt.Expr, types.Type]:
    if raw_fail is None:
        tol = None
    elif raw_fail == "tolerate":
        tol = frozenset({1})
    else:
        tol, fdiags = syntax.parse_tolerate_codes(raw_fail["tolerate"], span)
        diags.extend(fdiags)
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
    counter: list[int],
    step_var: Mapping[str, str],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
    *,
    span: diagnostics.SourceSpan | None = None,
    step_name: str = "",
    infer_state: _InferState | None = None,
    inferred_ports: set[str] | None = None,
) -> tuple[abt.Expr | None, types.Type | None]:
    senv = dict(env)
    each = _elab_each(step.get("each"), path, senv, counter, diags)
    if each is None:
        return None, None
    loops, items = each
    be, bt = _elab_step_body(
        step,
        path,
        senv,
        items,
        resolver,
        diags,
        span,
        counter=counter,
        step_name=step_name,
        infer_state=infer_state,
        inferred_ports=inferred_ports,
    )
    if be is None or bt is None:
        return None, None
    wp, pd = (
        syntax.parse_pred(step["when"], senv, syntax.span_of(step, path, "when")) if "when" in step else (None, ())
    )
    diags.extend(pd)
    fail_span = syntax.span_of(step, path, "on_failure") if "on_failure" in step else None
    be, bt = _wrap_modifiers(be, bt, wp, step.get("on_failure"), diags, fail_span)
    for loop in reversed(loops):
        be = abt.MapExpr(loop.binder, _subst_zip_expr(be, loop.aliases), loop.over)
        bt = types.ListT(bt)
    if after := step.get("after"):
        deps: list[str] = []
        for idx, dep in enumerate(after):
            if dep not in step_var:
                _err(
                    diags,
                    diagnostics.Code.E201,
                    f"Unknown step {dep!r} in `after:`",
                    "Reference an earlier step name in `after:`.",
                    syntax.span_of(after, path, idx),
                )
                return None, None
            deps.append(step_var[dep])
        be = abt.AfterExpr(tuple(deps), be)
    return be, bt


def _collect_read_keys(
    bindings: Sequence[abt.Binding],
    alias_origin: Mapping[str, tuple[tuple[str, str], types.Type, str]],
) -> tuple[set[str], set[tuple[str, str]]]:
    """Collect step vars read whole and `(step_var, field)` pairs read by downstream expressions."""
    read_whole: set[str] = set()
    read_fields: set[tuple[str, str]] = set()
    alias_vars = {b.var for b in bindings if not b.var.startswith("_step_")}

    def walk(node: Any) -> None:
        if isinstance(node, (abt.FieldExpr, abt.Var)):
            key = _canonical_key(node, alias_origin)
            if key is not None:
                if key[1]:
                    read_fields.add(key)
                else:
                    read_whole.add(key[0])
                return
            if isinstance(node, abt.Var):
                read_whole.add(node.name)
                return

        def _visit(child: Any) -> Any:
            walk(child)
            return child

        abt.map_children(node, _visit)

    for b in bindings:
        if b.var in alias_vars:
            continue
        walk(b.expr)
    return read_whole, read_fields


def _derive_unread_outputs(
    workflow_name: str,
    step_producers: Sequence[infer.Producer],
    bindings: list[abt.Binding],
    alias_origin: Mapping[str, tuple[tuple[str, str], types.Type, str]],
    used: set[str],
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
) -> list[tuple[str, abt.Expr]]:
    read_whole, read_fields = _collect_read_keys(bindings, alias_origin)
    wf_outs: list[tuple[str, abt.Expr]] = []
    seen: set[str] = set()
    for producer in step_producers:
        if producer.synthesized or producer.producer_id in read_whole:
            continue
        step_name = producer.producer_id.removeprefix("_step_")
        for out in producer.outputs:
            if out.canonical_key in read_fields or (out.canonical_key[1] == "" and out.canonical_key[0] in read_whole):
                continue
            if out.port_name in seen:
                _err(
                    diags,
                    diagnostics.Code.E202,
                    f"Workflow {workflow_name!r} has two outputs named {out.port_name!r}",
                    "Say which with `outputs=`.",
                    span,
                )
                continue
            seen.add(out.port_name)
            if isinstance(out.expr, abt.Var) and not out.expr.name.startswith("_step_"):
                wf_outs.append((out.port_name, out.expr))
                continue
            base = f"{step_name}_out" if out.canonical_key[1] == "" else f"{step_name}_{out.port_name}"
            bname = base
            suffix = 2
            while bname in used:
                bname = f"{base}_{suffix}"
                suffix += 1
            used.add(bname)
            label = f"{step_name}.out" if out.canonical_key[1] == "" else f"{step_name}.{out.port_name}"
            bindings.append(abt.Binding(bname, out.expr, abt.StepMeta(label, origin=span)))
            wf_outs.append((out.port_name, abt.Var(bname)))
    return wf_outs


def elaborate_workflow(
    doc: WorkflowWicDoc,
    resolver: syntax.ToolResolver,
    *,
    policy: infer.InferencePolicy | None = None,
    promote_unbound: bool = False,
    derive_outputs: bool = False,
) -> tuple[abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate a Stage-1 validated WorkflowWicDoc into a verified Kernel `abt.Workflow`."""
    data = doc.data
    path = doc.path
    wf_name = data["workflow"]
    diags: list[diagnostics.Diagnostic] = []

    base_policy = policy if policy is not None else infer.InferencePolicy()
    raw_convs = data.get("converters") or ()
    extra_convs: list[abt.Task | abt.Workflow] = []
    for idx, cref in enumerate(raw_convs):
        cspan = syntax.span_of(raw_convs, path, idx)
        ctarget, _ = _target_of(cref, cspan, path, resolver, diags)
        if ctarget is not None:
            extra_convs.append(ctarget)
    if extra_convs:
        merged_convs = tuple(dict.fromkeys((*base_policy.converters, *extra_convs)))
        eff_policy = replace(base_policy, converters=merged_convs)
    else:
        eff_policy = base_policy

    in_map = data.get("inputs") or {}
    inputs = [
        p for n, d in in_map.items() if (p := _parse_port(n, d, syntax.span_of(in_map, path, n), diags)) is not None
    ]
    env: dict[str, types.Type] = {p.name: p.typ for p in inputs}
    used: set[str] = set(env)
    bindings: list[abt.Binding] = []
    step_var: dict[str, str] = {}
    counter = [0]

    in_ports = tuple(infer.OutputPort(p.name, p.typ, abt.Var(p.name), (p.name, ""), p.name) for p in inputs)
    input_producers: list[infer.Producer] = [infer.Producer("<inputs>", in_ports, is_input=True)] if in_ports else []
    alias_origin: dict[str, tuple[tuple[str, str], types.Type, str]] = {
        p.name: ((p.name, ""), p.typ, p.name) for p in inputs
    }
    state = _InferState(
        workflow_name=wf_name,
        policy=eff_policy,
        promote_unbound=promote_unbound,
        inputs=inputs,
        env=env,
        used=used,
        bindings=bindings,
        step_producers=[],
        input_producers=input_producers,
        alias_origin=alias_origin,
        step_types={},
        superseded=set(),
        counter=counter,
    )

    for sname, step in (data.get("steps") or {}).items():
        sspan = syntax.span_of(step, path)
        inferred_ports: set[str] = set()
        be, bt = _elab_step_expr(
            step,
            path,
            env,
            counter,
            step_var,
            resolver,
            diags,
            span=sspan,
            step_name=sname,
            infer_state=state,
            inferred_ports=inferred_ports,
        )
        if be is None or bt is None:
            continue

        sbind = f"_step_{sname}"
        origin: object = infer.StepOrigin(sspan, frozenset(inferred_ports)) if inferred_ports else sspan
        meta = abt.StepMeta(sname, frozenset(step.get("labels") or ()), origin, step.get("title"))
        bindings.append(abt.Binding(sbind, be, meta))
        step_var[sname] = sbind
        env[sbind] = bt
        state.step_types[sbind] = bt

        out_aliases: dict[str, str] = {}
        raw_outs = step.get("out")
        if isinstance(raw_outs, TaggedScalar):
            bname = str(raw_outs.value)
            bspan = syntax.span_of(step, path, "out")
            if _claim_binder(bname, used, bspan, diags):
                bindings.append(abt.Binding(bname, abt.Var(sbind), abt.StepMeta(f"{sname}.out", origin=bspan)))
                env[bname] = bt
                out_aliases[""] = bname
                alias_origin[bname] = ((sbind, ""), bt, sname)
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
                    out_aliases[pname] = bname
                    alias_origin[bname] = ((sbind, pname), pt, f"{sname}.{pname}")

        new_producer = _build_step_producer(sname, sbind, bt, out_aliases)
        data_expr = be.body if isinstance(be, abt.AfterExpr) else be
        read_whole, read_fields = _collect_read_keys((abt.Binding(sbind, data_expr, meta),), alias_origin)
        out_types = tuple(out.typ for out in new_producer.outputs)
        if out_types and (read_whole or read_fields):
            for prev in (*state.step_producers, *state.input_producers):
                for pout in prev.outputs:
                    was_read = (
                        pout.canonical_key in read_fields
                        or (pout.canonical_key[1] == "" and pout.canonical_key[0] in read_whole)
                        or prev.producer_id in read_whole
                    )
                    if was_read and any(infer.advances_type(pout.typ, ot) for ot in out_types):
                        state.superseded.add(pout.canonical_key)
        state.step_producers.append(new_producer)

    out_map = data.get("outputs") or {}
    wf_outs: list[tuple[str, abt.Expr]] = []
    if out_map:
        for on, ov in out_map.items():
            oe, _ = _elab_val(ov, None, syntax.span_of(out_map, path, on), env, diags)
            if oe is not None:
                wf_outs.append((on, oe))
    elif derive_outputs:
        wf_outs = _derive_unread_outputs(wf_name, state.step_producers, bindings, alias_origin, used, doc.span, diags)
    if any(d.severity is diagnostics.Severity.ERROR for d in diags):
        return None, tuple(diags)
    wf = conventions.bind_step_outputs(
        abt.Workflow(wf_name, tuple(inputs), tuple(bindings), tuple(wf_outs), title=data.get("title"))
    )
    checked = statics.check_workflow(wf)
    return (wf, tuple(diags)) if checked.ok else (None, tuple(static_error_to_diagnostic(e) for e in checked.errors))
