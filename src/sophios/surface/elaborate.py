"""Stage 2a coercion elaboration, bidirectional YAML literals, and StaticError mapping (§3.2, §7)."""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import TYPE_CHECKING, Any, assert_never, cast
from ruamel.yaml.comments import TaggedScalar

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from . import syntax

if TYPE_CHECKING:
    from .wic import MapDict, NeedsDict, StepDict, ToolWicDoc, WorkflowWicDoc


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
            return syntax.diag_err(diagnostics.Code.E202, f"Duplicate {kind} {name!r}", f"Rename duplicate {name!r}.", span)
        case statics.TypeMismatch(exp, act, ctx):
            return syntax.diag_err(diagnostics.Code.E203, f"Type mismatch in {ctx}: expected {exp}, got {act}", "Match declared type.", span)
        case statics.MissingInput(target, port):
            return syntax.diag_err(diagnostics.Code.E204, f"Missing input {port!r} for {target!r}", f"Pass `{port}` in `in:`.", span)
        case statics.NonExhaustive(missing, extra):
            detail = ", ".join(p for p in (
                f"missing {sorted(missing)}" if missing else "", f"extra {sorted(extra)}" if extra else "") if p)
            return syntax.diag_err(diagnostics.Code.E205, f"Non-exhaustive match ({detail})", "Cover every Sum arm once.", span)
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
            depth += 1 if ch in "([" else (-1 if ch in ")]" else 0)
            if ch == "=" and depth == 0:
                return text[:i].strip(), text[i + 1:].strip()
    return text.strip(), None


def _scalar_val(val: Any) -> tuple[abt.Val, types.Type] | None:
    if isinstance(val, bool):
        return abt.BoolVal(bool(val)), types.BOOL
    if isinstance(val, int):
        return abt.IntVal(int(val)), types.INT
    if isinstance(val, float):
        return abt.FloatVal(float(val)), types.FLOAT
    if isinstance(val, str):
        return abt.StringVal(str(val)), types.STRING
    if val is None:
        return abt.UNIT_VAL, types.UNIT
    return None


def _check_val(
    raw: Any,
    expected: syntax.SurfaceType,
    span: diagnostics.SourceSpan | None,
    diags: list[diagnostics.Diagnostic],
) -> abt.Val | None:
    val = syntax.unwrap_ii(raw)
    if isinstance(expected, syntax.UnionT):
        hits: list[tuple[str, abt.Val]] = []
        for member in expected.members:
            probe: list[diagnostics.Diagnostic] = []
            mv = _check_val(val, member, span, probe)
            if not probe and mv is not None:
                hits.append((syntax.union_label(member), mv))
        if len(hits) == 1:
            return abt.InjVal(hits[0][0], hits[0][1])
        msg = f"Ambiguous literal ({', '.join(h[0] for h in hits)})" if hits else "Literal matches no union arm"
        _err(diags, diagnostics.Code.E203, msg, "Disambiguate or match a union arm.", span)
        return None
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
    if (sv := _scalar_val(val)) is not None and sv[1] == expected:
        return sv[0]
    if isinstance(expected, types.ListT) and isinstance(val, list):
        start = len(diags)
        vs = [v for it in val if (v := _check_val(it, expected.elem, span, diags)) is not None]
        return abt.ListVal(tuple(vs)) if len(diags) == start else None
    if isinstance(expected, types.MapT) and isinstance(val, dict):
        start = len(diags)
        mp = [(k, v) for k, rv in val.items() if isinstance(k, str) and (
            v := _check_val(rv, expected.value, span, diags)) is not None]
        return abt.MapVal(tuple(mp)) if len(diags) == start else None
    if isinstance(expected, types.RecordT) and isinstance(val, dict):
        start = len(diags)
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
    val: Any, expected: syntax.SurfaceType, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Expr | None, tuple[diagnostics.Diagnostic, ...]]:
    """Bidirectionally check a YAML 1.2 literal value against a SurfaceType (§3.2)."""
    exp_k, ld = syntax.lower_surface_type(expected, span)
    if ld or exp_k is None:
        return None, ld
    diags: list[diagnostics.Diagnostic] = []
    checked = _check_val(val, expected, span, diags)
    return (abt.Lit(checked, exp_k), ()) if checked is not None and not diags else (None, tuple(diags))


def coerce_expr(
    expr: abt.Expr, actual: types.Type, expected: syntax.SurfaceType, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Expr | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate an already-typed expression into `expected` per §3.2 coercion rules."""
    exp_k, ld = syntax.lower_surface_type(expected, span)
    if ld or exp_k is None:
        return None, ld
    if actual == exp_k:
        return expr, ()
    if isinstance(exp_k, types.AnyT):
        return abt.BoxExpr(expr), ()
    if types.refines(actual, exp_k):
        return abt.WidenExpr(expr, exp_k), ()
    if isinstance(expected, syntax.UnionT) and isinstance(exp_k, types.SumT):
        hits = [
            (syntax.union_label(m), c)
            for m in expected.members
            for c, d in (coerce_expr(expr, actual, m, span),)
            if not d and c is not None
        ]
        if len(hits) == 1:
            return abt.InjExpr(hits[0][0], hits[0][1], exp_k), ()
    if types.is_opt(exp_k) and isinstance(exp_k, types.SumT):
        inner, idg = coerce_expr(expr, actual, exp_k.arms["Some"], span)
        if not idg and inner is not None:
            return abt.InjExpr("Some", inner, exp_k), ()
    if (
        types.is_enum(actual) and types.is_enum(exp_k)
        and isinstance(actual, types.SumT) and isinstance(exp_k, types.SumT)
        and set(actual.arms) <= set(exp_k.arms)
    ):
        arms = tuple(abt.CaseArm(lbl, "_", abt.InjExpr(lbl, abt.Lit(abt.UNIT_VAL), exp_k)) for lbl in actual.arms)
        return abt.CaseExpr(expr, arms), ()
    if isinstance(actual, types.RecordT) and isinstance(exp_k, types.RecordT):
        if set(exp_k.fields) <= set(actual.fields) and all(actual.fields[k] == v for k, v in exp_k.fields.items()):
            return abt.RecordExpr(tuple((k, abt.FieldExpr(expr, k)) for k in exp_k.fields)), ()
    return None, (syntax.diag_err(diagnostics.Code.E203, f"Cannot coerce {actual} to {expected}", "Match expected type.", span),)


def _parse_port(
    name: str, text: str, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> abt.PortDecl | None:
    type_s, def_s = _split_default(text)
    st, td = syntax.parse_type_expr(type_s, span)
    diags.extend(td)
    if st is None:
        return None
    kt, ld = syntax.lower_surface_type(st, span)
    diags.extend(ld)
    if kt is None:
        return None
    val: abt.Val | None = None
    if def_s is not None:
        raw, yd = syntax.parse_yaml(def_s, span.path if span else "<default>")
        diags.extend(yd)
        if yd or (val := _check_val(raw, st, span, diags)) is None:
            return None
    return abt.PortDecl(name, kt, val)


def _quoted_tmpl(raw: str, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]) -> abt.Template | None:
    if not (len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"'):
        _err(diags, diagnostics.Code.E102, f"Expected quoted string, got {raw!r}", 'Quote as "...".', span)
        return None
    tmpl, xd = syntax.parse_str_template(bytes(raw[1:-1], "utf-8").decode("unicode_escape"), span)
    diags.extend(xd)
    return tmpl


def _parse_output(
    name: str, text: str, span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> abt.OutputDecl | None:
    m = re.match(r"^(.*?)\s+(text\s+from|from)\s+(.+)$", text.strip())
    if not m:
        _err(diags, diagnostics.Code.E102, f"Invalid output {text!r}",
             'Use `<Type> from "<glob>" | stdout | stderr`.', span)
        return None
    st, td = syntax.parse_type_expr(m.group(1), span)
    diags.extend(td)
    typ, ld = syntax.lower_surface_type(st, span) if st is not None else (None, ())
    diags.extend(ld)
    if typ is None:
        return None
    src = m.group(3).strip()
    is_text = m.group(2).startswith("text")
    if is_text and typ != types.STRING:
        _err(diags, diagnostics.Code.E203, "`text from` needs String", "Use `String text from`.", span)
        return None
    if src in ("stdout", "stderr"):
        cap: abt.StdoutCapture | abt.StderrCapture = abt.StdoutCapture() if src == "stdout" else abt.StderrCapture()
        if is_text:
            return abt.OutputDecl(name, typ, abt.TextOfCapture(cap))
        if not isinstance(typ, types.FileT):
            _err(diags, diagnostics.Code.E203,
                 f"`from {src}` captures File; use `String text from {src}` for text", "Use File or `text from`.", span)
            return None
        return abt.OutputDecl(name, typ, cap)
    is_path = not is_text and src.startswith("path ")
    tmpl = _quoted_tmpl(src[5:].strip() if is_path else src, span, diags)
    if tmpl is None:
        return None
    if is_text:
        return abt.OutputDecl(name, typ, abt.TextOfCapture(tmpl))
    return abt.OutputDecl(name, typ, abt.PathCapture(tmpl) if is_path else abt.GlobCapture(tmpl))


def _elab_needs(raw: NeedsDict | None, path: str, diags: list[diagnostics.Diagnostic]) -> abt.Needs:
    if not raw:
        return abt.Needs()
    mem = syntax.parse_quantity(raw["memory"], "bytes", syntax.span_of(
        raw, path, "memory")) if "memory" in raw else (None, ())
    disk = syntax.parse_quantity(raw["disk"], "bytes", syntax.span_of(
        raw, path, "disk")) if "disk" in raw else (None, ())
    time_s = syntax.parse_quantity(raw["time"], "time", syntax.span_of(
        raw, path, "time")) if "time" in raw else (None, ())
    diags.extend(mem[1] + disk[1] + time_s[1])
    env_pairs: list[tuple[str, abt.Template]] = []
    env_map = raw.get("env") or {}
    for k, v in env_map.items():
        tmpl, td = syntax.parse_str_template(v, syntax.span_of(env_map, path, k))
        diags.extend(td)
        if tmpl is not None:
            env_pairs.append((k, tmpl))
    return abt.Needs(raw.get("cores"), mem[0], disk[0], raw.get("gpus"), time_s[0], raw.get("network"), tuple(env_pairs))


def _check_task_result(task: abt.Task, span: diagnostics.SourceSpan | None) -> tuple[abt.Task | None, tuple[diagnostics.Diagnostic, ...]]:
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
    outs = [o for n, d in out_map.items() if (o := _parse_output(
        n, d, syntax.span_of(out_map, path, n), diags)) is not None]
    needs = _elab_needs(data.get("needs"), path, diags)
    stages: list[abt.Stage] = []
    for stg in data.get("stage") or ():
        sspan = syntax.span_of(stg, path)
        if "input" in stg:
            at, td = syntax.parse_str_template(stg.get("as") or f"{{{stg['input']}}}", sspan)
            diags.extend(td)
            if at is not None:
                stages.append(abt.StageInput(stg["input"], at, stg.get("writable", False)))
        elif "name" in stg and "text" in stg:
            nt, nd = syntax.parse_str_template(stg["name"], sspan)
            ct, cd = syntax.parse_str_template(stg["text"], sspan)
            diags.extend(nd + cd)
            if nt is not None and ct is not None:
                stages.append(abt.StageText(nt, ct))
        else:
            _err(diags, diagnostics.Code.E102, "Stage needs `input:` or `name:`+`text:`", "Complete stage.", sspan)
    if diags:
        return None, tuple(diags)

    labels = frozenset(data.get("labels") or ())
    container = data.get("container")
    if "script" in data:
        bt, bd = syntax.parse_str_template(data["script"], doc.span)
        if bd or bt is None:
            return None, bd
        interp = tuple(data.get("interp") or ("bash", "-euo", "pipefail"))
        return _check_task_result(abt.ScriptTask(data["tool"], tuple(ports), tuple(outs), bt, interp, container, tuple(stages), needs, labels), doc.span)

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
            return None, (syntax.diag_err(diagnostics.Code.E102, "`entrypoint:` requires `container:`", "Add `container:`.", doc.span),)
        exec_cmd: abt.ExecCmd = abt.Entrypoint(container, words)
    else:
        if not words:
            return None, (syntax.diag_err(diagnostics.Code.E102, "`command:` cannot be empty", "Provide a program.", doc.span),)
        exec_cmd = abt.Command(words[0], words[1:], container)
    stdin_ref = abt.PortRef(data["stdin"]) if "stdin" in data else None
    task = abt.ExecTask(data["tool"], tuple(ports), tuple(outs), exec_cmd,
                        stdin_ref, stdout_t, stderr_t, tuple(stages), needs, labels)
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


def _elab_val(
    raw: Any,
    expected: syntax.SurfaceType | None,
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
        exp_k, _ = syntax.lower_surface_type(expected, span)
        return (coerced, exp_k) if coerced is not None else (None, None)
    if expected is not None:
        le, ld = check_yaml_literal(raw, expected, span)
        diags.extend(ld)
        exp_k, _ = syntax.lower_surface_type(expected, span)
        return (le, exp_k) if le is not None else (None, None)
    if (sv := _scalar_val(syntax.unwrap_ii(raw))) is not None:
        return abt.Lit(sv[0], sv[1]), sv[1]
    _err(diags, diagnostics.Code.E203, "Literal needs a type context", "Provide expected type.", span)
    return None, None


def _elab_arm(
    body: Any,
    expected: types.Type | None,
    span: diagnostics.SourceSpan,
    path: str,
    env: Mapping[str, types.Type],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    if isinstance(body, dict) and any(k in body for k in ("run", "match", "choose")):
        return _elab_step_body(cast("StepDict", body), path, env, resolver, diags)
    return _elab_val(body, expected, span, env, diags)


def _elab_step_body(
    step: StepDict,
    path: str,
    env: Mapping[str, types.Type],
    resolver: syntax.ToolResolver,
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, types.Type | None]:
    span = syntax.span_of(step, path)
    if "run" in step:
        ref = step["run"]
        target, rd = resolver.resolve(ref, span)
        diags.extend(rd)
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
                _err(diags, diagnostics.Code.E204, f"Missing input {p.name!r} for {ref!r}", f"Pass `{p.name}`.", span)
        known = {p.name for p in target.inputs}
        for ek in in_map:
            if ek not in known:
                _err(diags, diagnostics.Code.E203, f"Unknown input {ek!r} for {ref!r}",
                     f"Allowed: {', '.join(sorted(known))}.", syntax.span_of(in_map, path, ek))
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
            _err(diags, diagnostics.Code.E203,
                 f"`match` needs Sum, got {st}", "Match on Sum/Opt/Enum.", syntax.span_of(mt, path))
            return None, None
        arms: list[abt.CaseArm] = []
        arm_t: types.Type | None = None
        cases = mt["cases"]
        for raw_lbl, arm in cases.items():
            lbl = "Null" if raw_lbl is None else str(raw_lbl)
            bname = lbl.lower()
            body = arm
            if isinstance(arm, dict) and "as" in arm:
                bname = str(arm["as"].value)
                rest = {k: v for k, v in arm.items() if k != "as"}
                body = rest["then"] if set(rest) == {"then"} else rest
            pt = st.arms.get(lbl)
            aenv = dict(env) | ({bname: pt} if pt is not None else {})
            be, bt = _elab_arm(body, arm_t, syntax.span_of(cases, path, raw_lbl), path, aenv, resolver, diags)
            if be is not None:
                arms.append(abt.CaseArm(lbl, bname, be))
                arm_t = arm_t or bt
        return abt.CaseExpr(se, tuple(arms)), arm_t

    if "choose" in step:
        ch = step["choose"]
        de, dt = _elab_arm(ch["default"], None, syntax.span_of(ch, path, "default"), path, env, resolver, diags)
        brs: list[abt.ChooseBranch] = []
        for br in ch["branches"]:
            ep, pd = syntax.parse_pred(br["when"], env, syntax.span_of(br, path, "when"))
            diags.extend(pd)
            be, _ = _elab_arm(br["then"], dt, syntax.span_of(br, path, "then"), path, env, resolver, diags)
            if ep is not None and be is not None:
                brs.append(abt.ChooseBranch(ep, be))
        return (abt.ChooseExpr(tuple(brs), de), dt) if de is not None else (None, None)
    return None, None


def project_output_type(step_t: types.Type, port: str) -> types.Type | None:
    """Compute the projected type of binding `out: { port: !& x }` on a step result."""
    match step_t:
        case types.RecordT() as rec if port in rec.fields:
            return rec.fields[port]
        case types.ListT(types.RecordT() as rec) if port in rec.fields:
            return types.ListT(rec.fields[port])
        case types.SumT() as opt if types.is_opt(opt) and isinstance(opt.arms["Some"], types.RecordT) and port in opt.arms["Some"].fields:
            return types.opt_t(opt.arms["Some"].fields[port])
        case types.ListT(types.SumT() as opt) if types.is_opt(opt) and isinstance(opt.arms["Some"], types.RecordT) and port in opt.arms["Some"].fields:
            return types.ListT(types.opt_t(opt.arms["Some"].fields[port]))
        case _:
            return None


def _opt_proj_arms(opt_t: types.SumT, port: str, c: int) -> tuple[abt.CaseArm, abt.CaseArm]:
    return (
        abt.CaseArm("Some", f"_s{c}", abt.InjExpr("Some", abt.FieldExpr(abt.Var(f"_s{c}"), port), opt_t)),
        abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), opt_t)),
    )


def _project_output(
    sbind: str, step_t: types.Type, port: str, counter: list[int], span: diagnostics.SourceSpan | None, diags: list[diagnostics.Diagnostic]
) -> tuple[abt.Expr | None, types.Type | None]:
    proj_t = project_output_type(step_t, port)
    if proj_t is None:
        _err(diags, diagnostics.Code.E203, f"Output {port!r} not found on {step_t}", "Check port name.", span)
        return None, None
    c = counter[0]
    counter[0] += 1
    match step_t:
        case types.RecordT():
            return abt.FieldExpr(abt.Var(sbind), port), proj_t
        case types.ListT(types.RecordT()):
            return abt.MapExpr(f"_i{c}", abt.FieldExpr(abt.Var(f"_i{c}"), port), abt.Var(sbind)), proj_t
        case types.SumT():
            assert isinstance(proj_t, types.SumT)
            return abt.CaseExpr(abt.Var(sbind), _opt_proj_arms(proj_t, port, c)), proj_t
        case types.ListT(types.SumT()):
            assert isinstance(proj_t, types.ListT) and isinstance(proj_t.elem, types.SumT)
            return abt.MapExpr(f"_i{c}", abt.CaseExpr(abt.Var(f"_i{c}"), _opt_proj_arms(proj_t.elem, port, c)), abt.Var(sbind)), proj_t
        case _:
            return None, None


def _elab_map_clause(
    mp: MapDict,
    path: str,
    env: Mapping[str, types.Type],
    used: set[str],
    counter: list[int],
    diags: list[diagnostics.Diagnostic],
) -> tuple[abt.Expr | None, str | None, types.Type | None]:
    mspan = syntax.span_of(mp, path)
    avar = str(mp["as"].value)
    if avar in used:
        _err(diags, diagnostics.Code.E202, f"Duplicate binder {avar!r}",
             "Use a unique name.", syntax.span_of(mp, path, "as"))
    used.add(avar)
    oe, ot = _resolve_ref(mp["over"], syntax.span_of(mp, path, "over"), env, diags)
    if oe is None or ot is None:
        return None, None, None
    if not isinstance(ot, types.ListT):
        _err(diags, diagnostics.Code.E203, f"`map.over` needs List, got {ot}", "Pass a List.", mspan)
        return None, None, None
    et = ot.elem
    if not mp.get("drop_nulls"):
        return oe, avar, et
    if not (types.is_opt(et) and isinstance(et, types.SumT)):
        _err(diags, diagnostics.Code.E203, f"`drop_nulls` needs List(Opt(T)), got {ot}", "Use List(Opt(...)).", mspan)
        return oe, avar, et
    inner_t = et.arms["Some"]
    c = counter[0]
    counter[0] += 1
    dn_arms = (abt.CaseArm("Some", f"_v{c}", abt.ListExpr((abt.Var(f"_v{c}"),),
               inner_t)), abt.CaseArm("Null", "_", abt.ListExpr((), inner_t)))
    return abt.FlattenExpr(abt.MapExpr(f"_o{c}", abt.CaseExpr(abt.Var(f"_o{c}"), dn_arms), oe)), avar, inner_t


def _wrap_modifiers(
    be: abt.Expr, bt: types.Type, wp: abt.Pred | None, raw_fail: Any
) -> tuple[abt.Expr, types.Type]:
    tol = None if raw_fail is None else (frozenset({1}) if raw_fail ==
                                         "tolerate" else frozenset(int(c) for c in raw_fail["tolerate"]))
    if wp is not None and tol is not None:
        opt_bt = types.opt_t(bt)
        arms = (abt.CaseArm("Some", "_", abt.TolerateExpr(tol, be)), abt.CaseArm(
            "Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), opt_bt)))
        return abt.CaseExpr(abt.GuardExpr(wp, abt.RecordExpr(())), arms), opt_bt
    if wp is not None:
        return abt.GuardExpr(wp, be), types.opt_t(bt)
    if tol is not None:
        return abt.TolerateExpr(tol, be), types.opt_t(bt)
    return be, bt


def elaborate_workflow(
    doc: WorkflowWicDoc, resolver: syntax.ToolResolver
) -> tuple[abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Elaborate a Stage-1 validated WorkflowWicDoc into a verified Kernel `abt.Workflow`."""
    data = doc.data
    path = doc.path
    diags: list[diagnostics.Diagnostic] = []
    in_map = data.get("inputs") or {}
    inputs = [p for n, d in in_map.items() if (p := _parse_port(
        n, d, syntax.span_of(in_map, path, n), diags)) is not None]
    env: dict[str, types.Type] = {p.name: p.typ for p in inputs}
    used: set[str] = set(env)
    bindings: list[abt.Binding] = []
    step_var: dict[str, str] = {}
    counter = [0]

    for sname, step in (data.get("steps") or {}).items():
        sspan = syntax.span_of(step, path)
        senv = dict(env)
        map_over: abt.Expr | None = None
        map_var: str | None = None
        if (mp := step.get("map")) is not None:
            map_over, map_var, et = _elab_map_clause(mp, path, env, used, counter, diags)
            if map_var is not None and et is not None:
                senv[map_var] = et

        be, bt = _elab_step_body(step, path, senv, resolver, diags)
        if be is None or bt is None:
            continue
        wp, pd = syntax.parse_pred(step["when"], senv, syntax.span_of(
            step, path, "when")) if "when" in step else (None, ())
        diags.extend(pd)
        be, bt = _wrap_modifiers(be, bt, wp, step.get("on_failure"))
        if map_over is not None and map_var is not None:
            be = abt.MapExpr(map_var, be, map_over)
            bt = types.ListT(bt)
        if after := step.get("after"):
            be = abt.AfterExpr(tuple(step_var.get(d, d) for d in after), be)

        sbind = f"_step_{sname}"
        bindings.append(abt.Binding(sbind, be, abt.StepMeta(sname, frozenset(step.get("labels") or ()), sspan)))
        step_var[sname] = sbind
        env[sbind] = bt

        outs = step.get("out") or {}
        for pname, btag in outs.items():
            bname = str(btag.value)
            bspan = syntax.span_of(outs, path, pname)
            if bname in used:
                _err(diags, diagnostics.Code.E202, f"Duplicate binder {bname!r}", "Use a unique name.", bspan)
                continue
            used.add(bname)
            pe, pt = _project_output(sbind, bt, pname, counter, bspan, diags)
            if pe is not None and pt is not None:
                bindings.append(abt.Binding(bname, pe, abt.StepMeta(f"{sname}.{pname}", origin=bspan)))
                env[bname] = pt

    out_map = data.get("outputs") or {}
    wf_outs = [(on, oe) for on, ov in out_map.items()
               for oe, _ in (_elab_val(ov, None, syntax.span_of(out_map, path, on), env, diags),) if oe is not None]
    if diags:
        return None, tuple(diags)
    wf = abt.Workflow(data["workflow"], tuple(inputs), tuple(bindings), tuple(wf_outs))
    checked = statics.check_workflow(wf)
    return (wf, ()) if checked.ok else (None, tuple(static_error_to_diagnostic(e) for e in checked.errors))
