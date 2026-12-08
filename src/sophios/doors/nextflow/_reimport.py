"""Structural `nf-lang` AST re-importer for `NextflowBackdoor`-emitted DSL2 bundles."""
from collections.abc import Mapping
from pathlib import Path
import re
import shlex
from typing import Any, cast

from sophios.kernel import abt, statics, types
from .codec import decode_nextflow

__all__ = ["try_reimport_sophios_module"]

_PROC_PREFIX_RE = re.compile(r"^PROC_(.+)_(\d+)$")
_SUBWF_PREFIX_RE = re.compile(r"^_subwf_(.+)_(\d+)$")
_TOL_CASE_RE = re.compile(r'case "\$__sophios_rc" in ([0-9|]+)\)')


def _ast_to_py(node: Any) -> Any:
    if not isinstance(node, Mapping):
        return None
    kind = node.get("k")
    if kind == "Call" and node.get("method") == "_nf_typed":
        args = node.get("args", {}).get("items", ())
        return _ast_to_py(args[0]) if args else None
    if kind == "Const":
        return node.get("v")
    if kind == "Neg":
        inner = _ast_to_py(node.get("expr"))
        return -inner if isinstance(inner, (int, float)) else None
    if kind == "List":
        return [_ast_to_py(it) for it in node.get("items", ())]
    if kind == "Map":
        return {str(_ast_to_py(e["key"])): _ast_to_py(e["val"]) for e in node.get("entries", ())}
    if kind in ("StaticCall", "Call") and node.get("method") == "valueOf":
        args = node.get("args", {}).get("items", ())
        return _ast_to_py(args[0]) if args else None
    return None


def _spec_to_type(spec: Mapping[str, Any]) -> types.Type:
    kind = spec["k"]
    if kind == "Bool":
        return types.BOOL
    if kind == "Int":
        return types.INT
    if kind == "Float":
        return types.FLOAT
    if kind == "String":
        return types.STRING
    if kind == "Any":
        return types.ANY
    if kind == "File":
        return types.FileT(spec.get("fmt"), spec.get("enc"), frozenset(spec.get("comps", ())))
    if kind == "Dir":
        of_spec = spec.get("of")
        return types.DirT(spec.get("fmt"), _spec_to_type(of_spec) if isinstance(of_spec, Mapping) else None)
    if kind == "List":
        return types.ListT(_spec_to_type(spec["elem"]))
    if kind == "Map":
        return types.MapT(_spec_to_type(spec["val"]))
    if kind == "Record":
        fields = spec.get("fields", {})
        return types.RecordT({str(k): _spec_to_type(v) for k, v in fields.items()})
    if kind == "Sum":
        arms = spec.get("arms", {})
        return types.SumT({str(k): _spec_to_type(v) for k, v in arms.items()})
    return types.ANY


def _unwrap_nf_typed(node: Any) -> tuple[Any, types.Type | None]:
    if isinstance(node, Mapping) and node.get("k") == "Call" and node.get("method") == "_nf_typed":
        args = node.get("args", {}).get("items", ())
        inner = args[0] if args else None
        spec_py = _ast_to_py(args[1]) if len(args) > 1 else None
        return inner, (_spec_to_type(spec_py) if isinstance(spec_py, Mapping) else None)
    return node, None


def _py_to_val(raw: Any, typ: types.Type | None = None) -> abt.Val:
    if isinstance(raw, bool):
        return abt.BoolVal(raw)
    if isinstance(raw, int):
        return abt.IntVal(raw)
    if isinstance(raw, float):
        return abt.FloatVal(raw)
    if isinstance(raw, str):
        return abt.StringVal(raw)
    if isinstance(raw, list):
        et = typ.elem if isinstance(typ, types.ListT) else None
        return abt.ListVal(tuple(_py_to_val(x, et) for x in raw))
    if isinstance(raw, Mapping):
        rk = raw.get("__kind__")
        if rk == "File":
            comp_list: list[tuple[str, abt.FileVal]] = []
            for p in raw.get("companions", ()):
                if isinstance(p, list) and len(p) == 2:
                    cv = _py_to_val(p[1], types.FileT())
                    if isinstance(cv, abt.FileVal):
                        comp_list.append((str(p[0]), cv))
            return abt.FileVal(
                str(raw["path"]),
                str(raw.get("basename") or ""),
                "",
                raw.get("fmt"),
                raw.get("enc"),
                tuple(comp_list),
            )
        if rk == "Directory":
            return abt.DirVal(str(raw["path"]), (), raw.get("fmt"))
        if rk == "Map":
            vt = typ.value if isinstance(typ, types.MapT) else None
            return abt.MapVal({str(k): _py_to_val(v, vt) for k, v in raw.get("entries", {}).items()})
        if rk == "Record":
            tmap = dict(typ.items) if isinstance(typ, types.RecordT) else {}
            return abt.RecordVal({str(k): _py_to_val(v, tmap.get(str(k))) for k, v in raw.get("fields", {}).items()})
        if "__tag__" in raw:
            lbl = str(raw["__tag__"])
            arm_t = typ.arms.get(lbl) if isinstance(typ, types.SumT) else None
            return abt.InjVal(lbl, _py_to_val(raw.get("__val__"), arm_t))
        if rk == "Dyn":
            inner_t = _spec_to_type(raw["spec"])
            return abt.DynVal(_py_to_val(raw.get("__val__"), inner_t))
    return abt.UNIT_VAL


def _spec_to_tmpl(raw: list[Any]) -> abt.Template:
    parts: list[str | abt.PortRef] = []
    for item in raw:
        if isinstance(item, list) and len(item) == 2:
            parts.append(abt.PortRef(str(item[0]), str(item[1]) if item[1] is not None else None))
        else:
            parts.append(str(item))
    return tuple(parts)


def _spec_to_word(raw: Mapping[str, Any]) -> abt.Word:
    kind = raw["k"]
    if kind == "Lit":
        return abt.LitWord(str(raw["t"]))
    if kind == "Hole":
        return abt.HoleWord(abt.PortRef(str(raw["p"]), raw.get("f")))
    if kind == "Join":
        join_parts: list[abt.LitWord | abt.HoleWord] = []
        for p in raw["parts"]:
            w = _spec_to_word(p)
            if isinstance(w, (abt.LitWord, abt.HoleWord)):
                join_parts.append(w)
        return abt.JoinWord(tuple(join_parts))
    if kind == "Flag":
        return abt.FlagWord(abt.PortRef(str(raw["p"]), raw.get("f")), tuple(_spec_to_word(w) for w in raw["ws"]))
    if kind == "Opt":
        return abt.OptWord(
            abt.PortRef(str(raw["p"]), raw.get("f")), str(raw["b"]), tuple(_spec_to_word(w) for w in raw["ws"])
        )
    return abt.RepeatWord(
        abt.PortRef(str(raw["p"]), raw.get("f")), str(raw["b"]), tuple(_spec_to_word(w) for w in raw["ws"])
    )


def _spec_to_stages(raw: list[Mapping[str, Any]]) -> tuple[abt.Stage, ...]:
    stages: list[abt.Stage] = []
    for st in raw:
        if st.get("sk") == "Input":
            stages.append(abt.StageInput(str(st["port"]), _spec_to_tmpl(st["as_name"]), bool(st.get("writable"))))
        else:
            stages.append(abt.StageText(_spec_to_tmpl(st["name"]), _spec_to_tmpl(st["content"])))
    return tuple(stages)


def _spec_to_outputs(
    raw: list[Mapping[str, Any]],
) -> tuple[tuple[abt.OutputDecl, ...], abt.Template | None, abt.Template | None]:
    decls: list[abt.OutputDecl] = []
    stdout_tmpl: abt.Template | None = None
    stderr_tmpl: abt.Template | None = None
    for ospec in raw:
        name = str(ospec["name"])
        typ = _spec_to_type(ospec["tspec"])
        ck = ospec["ck"]
        tmpl = _spec_to_tmpl(ospec.get("tmpl", []))
        if ck == "Stdout":
            if tmpl and tmpl != ("stdout",):
                stdout_tmpl = tmpl
            decls.append(abt.OutputDecl(name, typ, abt.StdoutCapture()))
        elif ck == "Stderr":
            if tmpl and tmpl != ("stderr",):
                stderr_tmpl = tmpl
            decls.append(abt.OutputDecl(name, typ, abt.StderrCapture()))
        elif ck == "Path":
            decls.append(abt.OutputDecl(name, typ, abt.PathCapture(tmpl)))
        elif ck == "Glob":
            decls.append(abt.OutputDecl(name, typ, abt.GlobCapture(tmpl)))
        elif ck == "TextOf":
            src_k = ospec.get("src_kind")
            if src_k == "Stdout" or (src_k is None and tmpl == ("stdout",)):
                decls.append(abt.OutputDecl(name, typ, abt.TextOfCapture(abt.StdoutCapture())))
            elif src_k == "Stderr" or (src_k is None and tmpl == ("stderr",)):
                decls.append(abt.OutputDecl(name, typ, abt.TextOfCapture(abt.StderrCapture())))
            else:
                decls.append(abt.OutputDecl(name, typ, abt.TextOfCapture(tmpl)))
    return tuple(decls), stdout_tmpl, stderr_tmpl


def _extract_redir_streams(
    expr: Mapping[str, Any],
) -> tuple[abt.PortRef | None, abt.Template | None, abt.Template | None]:
    stdin_ref: abt.PortRef | None = None
    stdout_t: abt.Template | None = None
    stderr_t: abt.Template | None = None

    def collect_bins(node: Any, acc: list[Mapping[str, Any]]) -> None:
        if isinstance(node, Mapping):
            if node.get("k") == "BinaryExpression" and node.get("op") == "+":
                collect_bins(node.get("left"), acc)
                collect_bins(node.get("right"), acc)
            else:
                acc.append(node)

    terms: list[Mapping[str, Any]] = []
    collect_bins(expr, terms)
    for idx, term in enumerate(terms[:-1]):
        val = _ast_to_py(term)
        nxt = terms[idx + 1]
        if val == " < " and nxt.get("k") == "Call" and nxt.get("method") == "_nf_sh":
            inner = (nxt.get("args", {}).get("items") or [None])[0]
            if isinstance(inner, Mapping) and inner.get("method") == "_nf_ref_str":
                rargs = inner.get("args", {}).get("items", ())
                if len(rargs) >= 3:
                    p = _ast_to_py(rargs[1])
                    f = _ast_to_py(rargs[2])
                    if isinstance(p, str):
                        stdin_ref = abt.PortRef(p, str(f) if isinstance(f, str) else None)
        elif val in (" > ", " 2> ") and nxt.get("k") == "Call" and nxt.get("method") == "_nf_sh":
            inner = (nxt.get("args", {}).get("items") or [None])[0]
            if isinstance(inner, Mapping) and inner.get("method") == "_nf_tmpl":
                targs = inner.get("args", {}).get("items", ())
                if targs and isinstance(raw_t := _ast_to_py(targs[0]), list):
                    parsed_t = _spec_to_tmpl(raw_t)
                    if val == " > ":
                        stdout_t = parsed_t
                    else:
                        stderr_t = parsed_t
    return stdin_ref, stdout_t, stderr_t


def _parse_proc_directives(directives: list[Mapping[str, Any]]) -> tuple[str | None, bool, abt.Needs]:
    container: str | None = None
    is_ep = False
    cores: int | None = None
    mem_bytes: int | None = None
    time_sec: int | None = None
    gpus: int | None = None
    for st in directives:
        expr = st.get("expr") or {}
        if expr.get("k") != "Call":
            continue
        mname = expr.get("method")
        items = expr.get("args", {}).get("items", ())
        arg0 = _ast_to_py(items[0]) if items else None
        if mname == "container" and isinstance(arg0, str):
            container = arg0
        elif mname == "containerOptions" and isinstance(arg0, str) and "--entrypoint" in arg0:
            is_ep = True
        elif mname == "cpus" and isinstance(arg0, int):
            cores = arg0
        elif mname == "memory" and isinstance(arg0, str) and arg0.endswith(" MB"):
            mem_bytes = int(arg0.removesuffix(" MB").strip()) * 1024 * 1024
        elif mname == "time" and isinstance(arg0, str) and arg0.endswith(" s"):
            time_sec = int(arg0.removesuffix(" s").strip())
        elif mname == "accelerator" and isinstance(arg0, int):
            gpus = arg0
    return container, is_ep, abt.Needs(cores=cores, memory_bytes=mem_bytes, gpus=gpus, time_seconds=time_sec)


def _reconstruct_proc_task(
    proc_node: Mapping[str, Any],
    fn_node: Mapping[str, Any],
    port_types: Mapping[str, types.Type],
    finish_expr: Mapping[str, Any] | None = None,
) -> tuple[abt.ExecTask | abt.ScriptTask, frozenset[int]]:
    pname = str(proc_node["name"])
    m = _PROC_PREFIX_RE.match(pname)
    orig_name = m.group(1) if m else pname
    container, is_ep, base_needs = _parse_proc_directives(proc_node.get("directives", []))

    if finish_expr is None:
        out_stmt = (proc_node.get("outputs") or [{}])[0].get("expr", {})
        tuple_items = out_stmt.get("args", {}).get("items", ())
        for item in tuple_items:
            if isinstance(item, Mapping) and item.get("method") == "val":
                cand = (item.get("args", {}).get("items") or [None])[0]
                if isinstance(cand, Mapping) and cand.get("method") == "_nf_finish_task":
                    finish_expr = cand
    fargs: list[Any] = list(finish_expr.get("args", {}).get("items", ())) if isinstance(finish_expr, Mapping) else []
    raw_stages = _ast_to_py(fargs[3]) if len(fargs) > 3 else []
    raw_outs = _ast_to_py(fargs[4]) if len(fargs) > 4 else []
    stages = _spec_to_stages(raw_stages or [])
    outputs, out_s, err_s = _spec_to_outputs(raw_outs or [])

    env_pairs: list[tuple[str, abt.Template]] = []
    explicit_ports: list[abt.PortDecl] | None = None
    word_specs: list[Mapping[str, Any]] | None = None
    body_str = ""
    interp: tuple[str, ...] = ("bash", "-euo", "pipefail")
    stdin_ref: abt.PortRef | None = None
    tol_codes: set[int] = set()

    for st in fn_node.get("code", ()):
        expr = st.get("expr") or {}
        ek = expr.get("k")
        if ek in ("DeclarationExpression", "AssignmentExpression"):
            vname = (expr.get("left") or {}).get("name")
            rhs = expr.get("right") or {}
            if vname == "portSpecs" and isinstance(raw_ps := _ast_to_py(rhs), list):
                explicit_ports = [
                    abt.PortDecl(str(p[0]), _spec_to_type(p[1]))
                    for p in raw_ps
                    if isinstance(p, list) and len(p) == 2 and isinstance(p[1], Mapping)
                ]
            elif vname == "envSpecs" and isinstance(raw_env := _ast_to_py(rhs), list):
                env_pairs = [(str(p[0]), _spec_to_tmpl(p[1])) for p in raw_env if isinstance(p, list) and len(p) == 2]
            elif vname == "wordSpecs" and isinstance(raw_ws := _ast_to_py(rhs), list):
                word_specs = raw_ws
            elif vname == "bodyTxt" and isinstance(raw_body := _ast_to_py(rhs), str):
                body_str = raw_body
            elif vname == "execLine":
                if word_specs is not None:
                    stdin_ref, r_out, r_err = _extract_redir_streams(rhs)
                    out_s = r_out or out_s
                    err_s = r_err or err_s
                elif isinstance(exec_lit := _ast_to_py(rhs), str) and " .sophios_script" in exec_lit:
                    interp = tuple(shlex.split(exec_lit.split(" .sophios_script", 1)[0]))
        elif ek == "Call" and expr.get("method") == "add":
            arg0 = _ast_to_py((expr.get("args", {}).get("items") or [None])[0])
            if isinstance(arg0, str):
                if ".sophios_entrypoint" in arg0 or "/.singularity.d/runscript" in arg0:
                    is_ep = True
                if (tm := _TOL_CASE_RE.search(arg0)) is not None:
                    tol_codes.update(int(tok) for tok in tm.group(1).split("|"))

    needs = abt.Needs(
        cores=base_needs.cores,
        memory_bytes=base_needs.memory_bytes,
        gpus=base_needs.gpus,
        time_seconds=base_needs.time_seconds,
        env=tuple(env_pairs),
    )
    inputs = tuple(explicit_ports) if explicit_ports is not None else tuple(
        abt.PortDecl(pn, pt) for pn, pt in port_types.items()
    )
    if word_specs is not None:
        words = [_spec_to_word(ws) for ws in word_specs]
        cmd: abt.ExecCmd = (
            abt.Entrypoint(container or "", tuple(words))
            if is_ep
            else abt.Command(words[0], tuple(words[1:]), container)
        )
        return (
            abt.ExecTask(
                name=orig_name,
                inputs=inputs,
                outputs=outputs,
                cmd=cmd,
                stdin=stdin_ref,
                stdout=out_s,
                stderr=err_s,
                stage=stages,
                needs=needs,
            ),
            frozenset(tol_codes),
        )
    return (
        abt.ScriptTask(
            name=orig_name,
            inputs=inputs,
            outputs=outputs,
            body=body_str,
            interp=interp,
            container=container,
            stage=stages,
            needs=needs,
        ),
        frozenset(tol_codes),
    )


def _ast_to_pred(expr: Mapping[str, Any], fvs: list[str]) -> abt.Pred:
    kind = expr.get("k")
    if kind == "BinaryExpression":
        op = expr.get("op")
        left = expr.get("left") or {}
        right = expr.get("right") or {}
        if op == "[" and left.get("k") == "Var" and left.get("name") == "_vals":
            idx = _ast_to_py(right)
            if isinstance(idx, int) and 0 <= idx < len(fvs):
                return abt.PVar(fvs[idx])
        if op == "==" and left.get("k") == "Prop" and _ast_to_py(left.get("prop")) == "__tag__":
            lbl = _ast_to_py(right)
            return abt.PIsTag(_ast_to_pred(left.get("obj") or {}, fvs), str(lbl))
        if op == "&&":
            return abt.PAnd(_ast_to_pred(left, fvs), _ast_to_pred(right, fvs))
        if op == "||":
            return abt.POr(_ast_to_pred(left, fvs), _ast_to_pred(right, fvs))
        if op == "[" and left.get("k") == "Prop" and _ast_to_py(left.get("prop")) == "fields":
            fld = _ast_to_py(right)
            return abt.PField(_ast_to_pred(left.get("obj") or {}, fvs), str(fld))
    if kind == "Not":
        return abt.PNot(_ast_to_pred(expr.get("expr") or {}, fvs))
    if kind == "Call":
        mname = expr.get("method")
        args = expr.get("args", {}).get("items", ())
        if mname == "_nf_index" and len(args) == 2:
            return abt.PIndex(_ast_to_pred(args[0], fvs), _ast_to_pred(args[1], fvs))
        if mname == "_nf_cmp" and len(args) == 3:
            cmp_op = cast(abt.CmpOp, str(_ast_to_py(args[0])))
            return abt.PCmp(cmp_op, _ast_to_pred(args[1], fvs), _ast_to_pred(args[2], fvs))
    inner_node, explicit_t = _unwrap_nf_typed(expr)
    py_val = _ast_to_py(inner_node)
    return abt.PLit(_py_to_val(py_val, explicit_t), explicit_t)


def _closure_last_expr(closure: Mapping[str, Any]) -> Mapping[str, Any]:
    code = closure.get("code") or []
    return (code[-1].get("expr") or {}) if code else {}


def _chan_ref_name(node: Any) -> str:
    if not isinstance(node, Mapping):
        return ""
    if node.get("k") == "Var":
        return str(node.get("name") or "")
    if node.get("k") == "Prop":
        base = _chan_ref_name(node.get("obj"))
        prop = _ast_to_py(node.get("prop"))
        return f"{base}.{prop}" if base and isinstance(prop, str) else ""
    return ""


def _mix_chain(expr: Mapping[str, Any]) -> list[str]:
    if expr.get("k") == "Call" and expr.get("method") == "mix":
        left = _mix_chain(expr.get("obj") or {})
        arg0 = (expr.get("args", {}).get("items") or [{}])[0]
        if isinstance(arg0, Mapping) and arg0.get("k") == "Var":
            return [*left, str(arg0["name"])]
        return [*left, "__inline_mix__"]
    if expr.get("k") == "Var":
        return [str(expr["name"])]
    return []


def _extract_sub_ports(wf_node: Mapping[str, Any]) -> list[abt.PortDecl] | None:
    for st in wf_node.get("main", ()):
        expr = st.get("expr") or {}
        if expr.get("k") == "AssignmentExpression" and (expr.get("left") or {}).get("name") == "_sub_ports":
            rhs = expr.get("right") or {}
            if rhs.get("k") == "Call" and rhs.get("method") == "_nf_typed":
                args = rhs.get("args", {}).get("items", ())
                if len(args) > 1 and isinstance(raw_ps := _ast_to_py(args[1]), list):
                    return [
                        abt.PortDecl(str(p[0]), _spec_to_type(p[1]))
                        for p in raw_ps
                        if isinstance(p, list) and len(p) == 2 and isinstance(p[1], Mapping)
                    ]
    return None


def _reconstruct_wf_def(
    wf_node: Mapping[str, Any],
    orig_wf_name: str,
    input_decls: tuple[abt.PortDecl, ...],
    procs_by_name: Mapping[str, Mapping[str, Any]],
    fns_by_name: Mapping[str, Mapping[str, Any]],
    wfs_by_name: Mapping[str, Mapping[str, Any]],
    base_dir: Path,
) -> abt.Workflow:
    takes = [str(p["name"]) for p in wf_node.get("takes", ()) if isinstance(p, Mapping)]
    ch_expr: dict[str, tuple[abt.Expr, types.Type]] = {}
    ch_var_name: dict[str, str] = {}
    for t_param, decl in zip(takes[1:], input_decls, strict=False):
        ch_expr[t_param] = (abt.Var(decl.name), decl.typ)
        ch_var_name[t_param] = decl.name

    rec_acc: dict[str, list[tuple[str, abt.Expr, types.Type]]] = {}
    list_acc: dict[str, list[tuple[abt.Expr, types.Type]]] = {}
    list_elem_t: dict[str, types.Type] = {}
    gv_acc: dict[str, list[str]] = {}
    after_acc: dict[str, list[str]] = {}
    after_is_root: dict[str, bool] = {}
    root_acts: set[str] = {"_ch_active_in"}
    act_deps: dict[str, tuple[str, ...]] = {}
    branch_info: dict[str, tuple[abt.Pred, str]] = {}
    case_arm_info: dict[str, tuple[str, str, str]] = {}
    map_info: dict[str, tuple[str, abt.Expr, types.Type]] = {}
    mbr_to_mrows: dict[str, str] = {}
    proc_args_acc: dict[str, list[tuple[str, abt.Expr, types.Type]]] = {}
    proc_args_acc_act: dict[str, str] = {}
    pending_proc_calls: dict[str, tuple[list[tuple[str, abt.Expr, types.Type]], str]] = {}
    pending_subwfs: dict[str, tuple[abt.Expr, types.Type, str]] = {}
    last_op_meta: Mapping[str, Any] | None = None
    gv_act: dict[str, str] = {}
    map_join_info: dict[str, tuple[abt.Expr, types.Type, list[str], str]] = {}
    map_fv_seq: dict[str, int] = {}
    bindings: list[abt.Binding] = []
    step_seq = 0

    def wrap_after(act_name: str, expr: abt.Expr) -> abt.Expr:
        deps = act_deps.get(act_name)
        return abt.AfterExpr(deps, expr) if deps else expr

    def emit_step(prefix: str, expr: abt.Expr, typ: types.Type, ch_name: str) -> None:
        nonlocal step_seq
        step_seq += 1
        bname = f"{prefix}_{step_seq}"
        bindings.append(abt.Binding(bname, expr, abt.StepMeta(bname)))
        ch_expr[ch_name] = (abt.Var(bname), typ)
        ch_var_name[ch_name] = bname

    def maybe_emit_step(prefix: str, expr: abt.Expr, typ: types.Type, ch_name: str, act_name: str) -> None:
        if act_name in root_acts:
            emit_step(prefix, expr, typ, ch_name)
        else:
            ch_expr[ch_name] = (expr, typ)

    for st in wf_node.get("main", ()):
        expr = st.get("expr") or {}
        if expr.get("k") == "Call" and expr.get("implicit_this"):
            callee = str(expr.get("method"))
            cargs = [str(a.get("name")) for a in expr.get("args", {}).get("items", ()) if isinstance(a, Mapping)]
            if callee in procs_by_name and f"_nf_sh_{callee}" in fns_by_name and cargs:
                tpk = cargs[0]
                pending_proc_calls[callee] = (proc_args_acc.get(tpk, []), proc_args_acc_act.get(tpk, ""))
            elif callee in wfs_by_name and not callee.startswith("OPAQUE_") and len(cargs) >= 1:
                act_ch = cargs[0]
                sub_m = _SUBWF_PREFIX_RE.match(callee)
                sub_orig = sub_m.group(1) if sub_m else callee
                sub_node = wfs_by_name[callee]
                explicit_sub = _extract_sub_ports(sub_node)
                sub_takes = [str(p["name"]) for p in sub_node.get("takes", ()) if isinstance(p, Mapping)][1:]
                sub_in_decls: list[abt.PortDecl] = []
                sub_call_args: list[tuple[str, abt.Expr]] = []
                for idx, (tp_name, arg_ch) in enumerate(zip(sub_takes, cargs[1:], strict=False)):
                    ae, at = ch_expr[arg_ch]
                    if explicit_sub is not None and idx < len(explicit_sub):
                        decl = explicit_sub[idx]
                    else:
                        decl = abt.PortDecl(tp_name.removeprefix("_in_"), at)
                    sub_in_decls.append(decl)
                    sub_call_args.append((decl.name, ae))
                sub_wf = _reconstruct_wf_def(
                    sub_node, sub_orig, tuple(sub_in_decls), procs_by_name, fns_by_name, wfs_by_name, base_dir
                )
                sub_checked = statics.check_workflow(sub_wf)
                pending_subwfs[callee] = (
                    wrap_after(act_ch, abt.CallExpr(sub_wf, tuple(sub_call_args))),
                    types.RecordT(sub_checked.output_types),
                    act_ch,
                )
            continue

        if expr.get("k") != "AssignmentExpression":
            continue
        lhs = str((expr.get("left") or {}).get("name") or "")
        rhs = expr.get("right") or {}

        # Process `.out.out.map { ... _nf_finish_task(...) }` or subworkflow `.out.out` projection
        proj_rhs = rhs.get("obj") or {} if rhs.get("k") == "Call" and rhs.get("method") == "map" else rhs
        if proj_rhs.get("k") == "Prop" and _ast_to_py(proj_rhs.get("prop")) == "out":
            inner_obj = proj_rhs.get("obj") or {}
            if inner_obj.get("k") == "Prop" and _ast_to_py(inner_obj.get("prop")) == "out":
                owner = str((inner_obj.get("obj") or {}).get("name") or "")
                if owner in pending_proc_calls:
                    arg_triples, pact = pending_proc_calls[owner]
                    ptypes = {an: at for an, _, at in arg_triples}
                    fin_expr: Mapping[str, Any] | None = None
                    if rhs.get("k") == "Call" and rhs.get("method") == "map":
                        cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
                        cand = (cl_body.get("items") or [None, {}])[1]
                        if isinstance(cand, Mapping) and cand.get("method") == "_nf_finish_task":
                            fin_expr = cand
                    task, tol_codes = _reconstruct_proc_task(
                        procs_by_name[owner], fns_by_name[f"_nf_sh_{owner}"], ptypes, fin_expr
                    )
                    call_e: abt.Expr = abt.CallExpr(task, tuple((an, ae) for an, ae, _ in arg_triples))
                    rec_t: types.Type = types.RecordT({o.name: o.typ for o in task.outputs})
                    if tol_codes:
                        call_e = abt.TolerateExpr(tol_codes, call_e)
                        rec_t = types.opt_t(rec_t)
                    maybe_emit_step("step", wrap_after(pact, call_e), rec_t, lhs, pact)
                    continue
                if owner in pending_subwfs and proj_rhs is rhs:
                    se, st_t, sact = pending_subwfs[owner]
                    maybe_emit_step("sub", se, st_t, lhs, sact)
                    continue

        # Track initialization of active channels for process inputs
        if lhs.startswith("_tin_"):
            if rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") != "join":
                src_act = _chan_ref_name(rhs.get("obj"))
                proc_args_acc[lhs] = []
                proc_args_acc_act[lhs] = src_act
            elif rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") == "join":
                join_call = rhs["obj"]
                prev = str((join_call.get("obj") or {}).get("name") or "")
                arg_ch = str(((join_call.get("args", {}).get("items") or [{}])[0]).get("name") or "")
                cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
                map_add = (cl_body.get("items") or [None, {}])[1].get("right") or {}
                aname = str(_ast_to_py(((map_add.get("entries") or [{}])[0]).get("key")))
                ae, at = ch_expr[arg_ch]
                proc_args_acc[lhs] = [*proc_args_acc.get(prev, []), (aname, ae, at)]
                proc_args_acc_act[lhs] = proc_args_acc_act.get(prev, "")
            continue
        if lhs.startswith("_tpk_"):
            prev = str((rhs.get("obj") or {}).get("name") or "")
            proc_args_acc[lhs] = proc_args_acc.get(prev, [])
            proc_args_acc_act[lhs] = proc_args_acc_act.get(prev, "")
            continue

        # OpaqueTask metadata & record emission
        if lhs.startswith(("_opin_", "_opsync_", "_opcids_", "_opch_", "_opcv_", "_opout_")):
            continue
        if lhs.startswith("_opmeta_") and rhs.get("k") == "Call" and rhs.get("method") == "_nf_typed":
            rargs = rhs.get("args", {}).get("items", ())
            raw_m = _ast_to_py(rargs[1]) if len(rargs) > 1 else None
            if isinstance(raw_m, Mapping):
                last_op_meta = raw_m
            continue
        if lhs.startswith("_oprec_") and last_op_meta is not None:
            in_ports = tuple(
                abt.PortDecl(str(p[0]), _spec_to_type(p[1])) for p in last_op_meta.get("inputs", ())
            )
            out_ports = tuple(
                abt.OutputDecl(str(o[0]), _spec_to_type(o[1])) for o in last_op_meta.get("outputs", ())
            )
            payload = dict(last_op_meta.get("payload") or {})
            if isinstance(mpaths := payload.pop("module_paths", None), list):
                payload["module_files"] = {
                    str(rel): (base_dir / str(rel)).read_text(encoding="utf-8")
                    for rel in mpaths
                    if (base_dir / str(rel)).is_file()
                }
            if isinstance(bpaths := payload.pop("bin_paths", None), list):
                payload["bin_files"] = {
                    str(rel): (base_dir / str(rel)).read_text(encoding="utf-8")
                    for rel in bpaths
                    if (base_dir / str(rel)).is_file()
                }
            op_task = abt.OpaqueTask(str(last_op_meta["name"]), "nextflow", payload, in_ports, out_ports)
            op_args = tuple(
                (str(pn), ch_expr[str(ach)][0])
                for pn, ach in last_op_meta.get("args", ())
                if str(ach) in ch_expr
            )
            op_act = str(last_op_meta.get("act") or "_ch_active_in")
            last_op_meta = None
            maybe_emit_step(
                "opaque",
                wrap_after(op_act, abt.CallExpr(op_task, op_args)),
                types.RecordT({o.name: o.typ for o in out_ports}),
                lhs,
                op_act,
            )
            continue

        # WidenExpr
        if lhs.startswith("_wid_") and rhs.get("k") == "Call" and rhs.get("method") == "_nf_widen":
            wargs = rhs.get("args", {}).get("items", ())
            src_ch = str((wargs[0] if wargs else {}).get("name") or "")
            spec_py = _ast_to_py(wargs[1]) if len(wargs) > 1 else None
            to_t = _spec_to_type(spec_py) if isinstance(spec_py, Mapping) else types.ANY
            ie, _ = ch_expr[src_ch]
            ch_expr[lhs] = (abt.WidenExpr(ie, to_t), to_t)
            continue

        # Var reference
        if lhs.startswith("_var_") and (rhs.get("obj") or {}).get("method") == "join":
            jcall = rhs["obj"]
            act_ch = _chan_ref_name((jcall.get("obj") or {}).get("obj"))
            src_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
            se, st_t = ch_expr[src_ch]
            ch_expr[lhs] = (wrap_after(act_ch, se), st_t)
            if src_ch in ch_var_name and not act_deps.get(act_ch):
                ch_var_name[lhs] = ch_var_name[src_ch]
            continue

        # Literal
        if lhs.startswith("_lit_"):
            act_ch = _chan_ref_name(rhs.get("obj"))
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            val_ast_raw = (cl_body.get("items") or [None, {}])[1]
            val_ast, explicit_t = _unwrap_nf_typed(val_ast_raw)
            raw_py = _ast_to_py(val_ast)
            val = _py_to_val(raw_py, explicit_t)
            inferred = abt.infer_val_type(val)
            lt = explicit_t or inferred or types.ANY
            ch_expr[lhs] = (wrap_after(act_ch, abt.Lit(val, lt)), lt)
            continue

        # Box / Unbox / Field / Inj / Flatten / GroupBy / Join
        if lhs.startswith("_box_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            act_ch = ""
            ie, _ = ch_expr[src_ch]
            ch_expr[lhs] = (wrap_after(act_ch, abt.BoxExpr(ie)), types.ANY)
            continue
        if lhs.startswith("_unbox_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            ub_call = (cl_body.get("items") or [None, {}])[1]
            spec_py = _ast_to_py((ub_call.get("args", {}).get("items") or [None, {}])[1])
            to_t = _spec_to_type(spec_py) if isinstance(spec_py, Mapping) else types.ANY
            ie, _ = ch_expr[src_ch]
            ch_expr[lhs] = (abt.UnboxExpr(ie, to_t), to_t)
            continue
        if lhs.startswith("_fld_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            idx_expr = (cl_body.get("items") or [None, {}])[1]
            fld = str(_ast_to_py(idx_expr.get("right")))
            te, tt = ch_expr[src_ch]
            ft = tt.fields[fld] if isinstance(tt, types.RecordT) else types.ANY
            ch_expr[lhs] = (abt.FieldExpr(te, fld), ft)
            continue
        if lhs.startswith("_inj_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            raw_inj = (cl_body.get("items") or [None, {}])[1]
            inj_node, explicit_as_t = _unwrap_nf_typed(raw_inj)
            m_py = _ast_to_py(inj_node)
            lbl = str(m_py["__tag__"]) if isinstance(m_py, Mapping) else "Some"
            pe, pt = ch_expr[src_ch]
            as_t = (
                explicit_as_t
                if isinstance(explicit_as_t, types.SumT)
                else (types.opt_t(pt) if lbl == "Some" else types.SumT({lbl: pt}))
            )
            ch_expr[lhs] = (abt.InjExpr(lbl, pe, as_t), as_t)
            continue
        if lhs.startswith("_flat_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            ie, it = ch_expr[src_ch]
            elem_t = it.elem if isinstance(it, types.ListT) else types.ListT(types.ANY)
            ch_expr[lhs] = (abt.FlattenExpr(ie), elem_t)
            continue
        if lhs.startswith("_grp_"):
            src_ch = str((rhs.get("obj") or {}).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            gb_call = (cl_body.get("items") or [None, {}])[1]
            key_f = str(_ast_to_py((gb_call.get("args", {}).get("items") or [None, {}])[1]))
            ie, it = ch_expr[src_ch]
            kt = it.elem.fields[key_f] if isinstance(it, types.ListT) and isinstance(
                it.elem, types.RecordT) else types.STRING
            ch_expr[lhs] = (abt.GroupByExpr(ie, key_f), types.ListT(types.RecordT({"items": it, "key": kt})))
            continue
        if lhs.startswith("_jn_"):
            jcall = rhs.get("obj") or {}
            l_ch = str((jcall.get("obj") or {}).get("name") or "")
            r_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            jr_call = (cl_body.get("items") or [None, {}])[1]
            jr_args = jr_call.get("args", {}).get("items", ())
            lk = str(_ast_to_py(jr_args[2]))
            rk = str(_ast_to_py(jr_args[3]))
            le, lt = ch_expr[l_ch]
            re_e, rt = ch_expr[r_ch]
            assert isinstance(lt, types.ListT) and isinstance(lt.elem, types.RecordT)
            assert isinstance(rt, types.ListT) and isinstance(rt.elem, types.RecordT)
            kt = lt.elem.fields[lk]
            ch_expr[lhs] = (
                abt.JoinExpr(le, re_e, lk, rk),
                types.ListT(types.RecordT({"key": kt, "left": lt.elem, "right": rt.elem})),
            )
            continue

        # Record / Workflow output accumulators
        if lhs.startswith(("_rec_", "_wf_out_")):
            if rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") != "join":
                prev_v = _chan_ref_name(rhs.get("obj"))
                if prev_v in rec_acc:
                    fields = rec_acc[prev_v]
                    ch_expr[lhs] = (
                        abt.RecordExpr(tuple((fn, fe) for fn, fe, _ in fields)),
                        types.RecordT({fn: ft for fn, _, ft in fields}),
                    )
                else:
                    rec_acc[lhs] = []
            elif rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") == "join":
                jcall = rhs["obj"]
                prev_v = str((jcall.get("obj") or {}).get("name") or "")
                f_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
                cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
                map_add = (cl_body.get("items") or [None, {}])[1].get("right") or {}
                fn = str(_ast_to_py(((map_add.get("entries") or [{}])[0]).get("key")))
                fe, ft = ch_expr[f_ch]
                rec_acc[lhs] = [*rec_acc.get(prev_v, []), (fn, fe, ft)]
            continue
        if lhs.startswith("_wf_rec_"):
            prev_v = str((rhs.get("obj") or {}).get("name") or "")
            wf_out_fields = [(fn, fe) for fn, fe, _ in rec_acc.get(prev_v, [])]
            return abt.Workflow(orig_wf_name, input_decls, tuple(bindings), tuple(wf_out_fields))

        # List / Zip / Product accumulators
        if lhs.startswith(("_lst_", "_zip_in_", "_prod_in_")):
            if rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") != "join":
                cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
                _, explicit_et = _unwrap_nf_typed((cl_body.get("items") or [None, {}])[1])
                et0 = explicit_et if explicit_et is not None else types.ANY
                list_acc[lhs] = []
                list_elem_t[lhs] = et0
                ch_expr[lhs] = (abt.ListExpr((), et0), types.ListT(et0))
            elif rhs.get("method") == "map" and (rhs.get("obj") or {}).get("method") == "join":
                jcall = rhs["obj"]
                prev_v = str((jcall.get("obj") or {}).get("name") or "")
                it_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
                ie, it = ch_expr[it_ch]
                items = [*list_acc.get(prev_v, []), (ie, it)]
                list_acc[lhs] = items
                if lhs.startswith("_lst_"):
                    et = list_elem_t.get(prev_v)
                    if et is None or et == types.ANY:
                        et = items[0][1]
                    list_elem_t[lhs] = et
                    ch_expr[lhs] = (abt.ListExpr(tuple(e for e, _ in items), et), types.ListT(et))
            continue
        if lhs.startswith("_zip_"):
            prev_v = str((rhs.get("obj") or {}).get("name") or "")
            items = list_acc.get(prev_v, [])
            ef = {f"_{i}": lt.elem for i, (_, lt) in enumerate(items) if isinstance(lt, types.ListT)}
            ch_expr[lhs] = (abt.ZipExpr(tuple(e for e, _ in items)), types.ListT(types.RecordT(ef)))
            continue
        if lhs.startswith("_prod_"):
            prev_v = str((rhs.get("obj") or {}).get("name") or "")
            items = list_acc.get(prev_v, [])
            ef = {f"_{i}": lt.elem for i, (_, lt) in enumerate(items) if isinstance(lt, types.ListT)}
            ch_expr[lhs] = (abt.ProductExpr(tuple(e for e, _ in items)), types.ListT(types.RecordT(ef)))
            continue

        # AfterExpr gating
        if lhs.startswith("_aft_act_"):
            prev_v = str((rhs.get("obj") or {}).get("name") or "")
            act_deps[lhs] = tuple(after_acc.get(prev_v, ()))
            if after_is_root.get(prev_v, False):
                root_acts.add(lhs)
            continue
        if lhs.startswith("_aft_"):
            if (rhs.get("obj") or {}).get("method") != "join":
                src_act = _chan_ref_name(rhs.get("obj"))
                after_acc[lhs] = list(act_deps.get(src_act, ()))
                after_is_root[lhs] = src_act in root_acts
            elif (rhs.get("obj") or {}).get("method") == "join":
                jcall = rhs["obj"]
                prev_v = str((jcall.get("obj") or {}).get("name") or "")
                dep_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
                dep_var = ch_var_name.get(dep_ch)
                if dep_var is None and dep_ch in ch_expr:
                    de, dt = ch_expr[dep_ch]
                    emit_step("dep", de, dt, dep_ch)
                    dep_var = ch_var_name[dep_ch]
                after_acc[lhs] = [*after_acc.get(prev_v, []), *([dep_var] if dep_var else [])]
                after_is_root[lhs] = after_is_root.get(prev_v, False)
            continue

        # Gather free vars for Predicates
        if lhs.startswith("_gv_"):
            if (rhs.get("obj") or {}).get("method") != "join":
                gv_acc[lhs] = []
                gv_act[lhs] = _chan_ref_name(rhs.get("obj"))
            elif (rhs.get("obj") or {}).get("method") == "join":
                jcall = rhs["obj"]
                prev_v = str((jcall.get("obj") or {}).get("name") or "")
                fv_ch = str(((jcall.get("args", {}).get("items") or [{}])[0]).get("name") or "")
                fv_var = ch_var_name.get(fv_ch)
                if fv_var is None and fv_ch in ch_expr:
                    fe, ft = ch_expr[fv_ch]
                    emit_step("fv", fe, ft, fv_ch)
                    fv_var = ch_var_name[fv_ch]
                gv_acc[lhs] = [*gv_acc.get(prev_v, []), *([fv_var] if fv_var else [])]
                gv_act[lhs] = gv_act.get(prev_v, "")
            continue

        # Guard & Choose branch sets
        if lhs.startswith(("_gbr_", "_cbr_")):
            gv_ch = str((rhs.get("obj") or {}).get("name") or "")
            fvs = gv_acc.get(gv_ch, [])
            cl = (rhs.get("args", {}).get("items") or [{}])[0]
            hit_stmt: Mapping[str, Any] = next((s for s in cl.get("code", ()) if s.get("label") == "hit"), {})
            pred = _ast_to_pred(hit_stmt.get("expr") or {}, fvs)
            branch_info[lhs] = (pred, gv_act.get(gv_ch, ""))
            continue
        if lhs.startswith("_grd_"):
            map_call = rhs.get("obj") or {}
            body_ch = str((map_call.get("obj") or {}).get("name") or "")
            mix_arg = (rhs.get("args", {}).get("items") or [{}])[0]
            gbr_name = str(((mix_arg.get("obj") or {}).get("obj") or {}).get("name") or "")
            pred, act_ch = branch_info[gbr_name]
            be, bt = ch_expr[body_ch]
            ch_expr[lhs] = (wrap_after(act_ch, abt.GuardExpr(pred, be)), types.opt_t(bt))
            continue
        if lhs.startswith("_choose_"):
            chain = _mix_chain(rhs)
            brs: list[abt.ChooseBranch] = []
            cbr_names = sorted((k for k in branch_info if k.startswith("_cbr_")),
                               key=lambda s: int(s.rsplit("_", 1)[1]))
            used_cbrs = cbr_names[-len(chain) + 1:] if len(chain) > 1 else []
            for cbr_n, b_ch in zip(used_cbrs, chain[:-1], strict=False):
                pred, _ = branch_info[cbr_n]
                be, _ = ch_expr[b_ch]
                brs.append(abt.ChooseBranch(pred, be))
            de, dt = ch_expr[chain[-1]]
            act_ch = branch_info[used_cbrs[0]][1] if used_cbrs else ""
            for cbr_n in used_cbrs:
                del branch_info[cbr_n]
            ch_expr[lhs] = (wrap_after(act_ch, abt.ChooseExpr(tuple(brs), de)), dt)
            continue

        # CaseExpr arms
        if lhs.startswith("_carm_"):
            scrut_ch = str((rhs.get("obj") or {}).get("name") or "")
            cl_body = _closure_last_expr((rhs.get("args", {}).get("items") or [{}])[0])
            lbl = str(_ast_to_py(cl_body.get("right")))
            case_arm_info[lhs] = (scrut_ch, lbl, f"_cb_{lhs.removeprefix('_carm_')}")
            continue
        if lhs.startswith("_cbind_"):
            carm_ch = str((rhs.get("obj") or {}).get("name") or "")
            scrut_ch, lbl, binder = case_arm_info[carm_ch]
            _, st_t = ch_expr[scrut_ch]
            arm_t = st_t.arms[lbl] if isinstance(st_t, types.SumT) else types.UNIT
            ch_expr[lhs] = (abt.Var(binder), arm_t)
            ch_var_name[lhs] = binder
            continue
        if lhs.startswith("_case_"):
            arm_chs = _mix_chain(rhs)
            carm_keys = sorted(case_arm_info, key=lambda s: int(s.rsplit("_", 1)[1]))[-len(arm_chs):]
            scrut_ch = case_arm_info[carm_keys[0]][0]
            se, _ = ch_expr[scrut_ch]
            arms: list[abt.CaseArm] = []
            res_t: types.Type = types.UNIT
            for ck, ach in zip(carm_keys, arm_chs, strict=False):
                _, lbl, binder = case_arm_info[ck]
                ae, res_t = ch_expr[ach]
                arms.append(abt.CaseArm(lbl, binder, ae))
            for ck in carm_keys:
                del case_arm_info[ck]
            ch_expr[lhs] = (abt.CaseExpr(se, tuple(arms)), res_t)
            continue

        # MapExpr
        if lhs.startswith("_mjoin_"):
            over_ch = str((rhs.get("obj") or {}).get("name") or "")
            gv_ch = str(((rhs.get("args", {}).get("items") or [{}])[0]).get("name") or "")
            oe, ot = ch_expr[over_ch]
            map_join_info[lhs] = (oe, ot, gv_acc.get(gv_ch, []), gv_act.get(gv_ch, ""))
            continue
        if lhs.startswith("_mbr_"):
            mj = str((rhs.get("obj") or {}).get("name") or "")
            map_join_info[lhs] = map_join_info[mj]
            continue
        if lhs.startswith("_mrows_"):
            mbr = str(((rhs.get("obj") or {}).get("obj") or {}).get("name") or "")
            map_join_info[lhs] = map_join_info[mbr]
            mbr_to_mrows[mbr] = lhs
            map_fv_seq[lhs] = 0
            continue
        if lhs.startswith("_mbind_"):
            mrows = str((rhs.get("obj") or {}).get("name") or "")
            oe, ot, _, _ = map_join_info[mrows]
            elem_t = ot.elem if isinstance(ot, types.ListT) else types.ANY
            binder = f"_mb_{lhs.removeprefix('_mbind_')}"
            ch_expr[lhs] = (abt.Var(binder), elem_t)
            ch_var_name[lhs] = binder
            map_info[mrows] = (binder, oe, ot)
            continue
        if lhs.startswith("_mfv_"):
            mrows = str((rhs.get("obj") or {}).get("name") or "")
            _, _, fvs, _ = map_join_info[mrows]
            idx = map_fv_seq.get(mrows, 0)
            map_fv_seq[mrows] = idx + 1
            if idx < len(fvs):
                fv_name = fvs[idx]
                fv_t = next((d.typ for d in input_decls if d.name == fv_name), None)
                if fv_t is None:
                    fv_t = next((t for c, (_, t) in ch_expr.items() if ch_var_name.get(c) == fv_name), types.ANY)
                ch_expr[lhs] = (abt.Var(fv_name), fv_t)
                ch_var_name[lhs] = fv_name
            continue
        if lhs.startswith("_map_"):
            # rhs is bch.map(...).groupTuple().map(...).mix(_mbr.empty.map(...))
            mix_arg = (rhs.get("args", {}).get("items") or [{}])[0]
            mbr_name = str((((mix_arg.get("obj") or {}).get("obj") or {}).get("name")) or "")
            bch_name = str(((((rhs.get("obj") or {}).get("obj") or {}).get(
                "obj") or {}).get("obj") or {}).get("name") or "")
            mrows_key = mbr_to_mrows[mbr_name]
            binder, oe, _ = map_info[mrows_key]
            _, _, _, m_act = map_join_info[mrows_key]
            be, bt = ch_expr[bch_name]
            maybe_emit_step("map", wrap_after(m_act, abt.MapExpr(binder, be, oe)), types.ListT(bt), lhs, m_act)
            continue

    return abt.Workflow(orig_wf_name, input_decls, tuple(bindings), ())


def try_reimport_sophios_module(
    mod: Mapping[str, Any], companion_params: Mapping[str, Any]
) -> abt.Workflow | None:
    """Reconstruct a Kernel `Workflow` if `mod` is a `NextflowBackdoor`-lowered `ScriptNode` AST."""
    workflows = mod.get("workflows") or []
    entry = next((w for w in workflows if w.get("entry")), None)
    if entry is None:
        return None
    wfs_by_name = {str(w["name"]): w for w in workflows if not w.get("entry") and w.get("name")}
    root_call_name: str | None = None
    in_specs: list[tuple[str, types.Type, abt.Val | None]] = []

    for st in entry.get("main", ()):
        expr = st.get("expr") or {}
        if expr.get("k") == "AssignmentExpression":
            lhs = str((expr.get("left") or {}).get("name") or "")
            rhs = expr.get("right") or {}
            if lhs.startswith("_root_in_") and rhs.get("method") == "value":
                pair = (rhs.get("args", {}).get("items") or [{}])[0].get("items", ())
                tern = pair[1] if len(pair) == 2 else {}
                if isinstance(tern, Mapping) and tern.get("k") == "Ternary":
                    if_t = tern.get("if_true") or {}
                    if_f = tern.get("if_false") or {}
                    t_args = if_t.get("args", {}).get("items", ())
                    idx_expr = t_args[0] if t_args else {}
                    if idx_expr.get("k") == "Call" and idx_expr.get("method") == "_nf_get_param":
                        gp_args = idx_expr.get("args", {}).get("items", ())
                        iname = str(_ast_to_py(gp_args[1])) if len(gp_args) > 1 else ""
                    else:
                        iname = str(_ast_to_py(idx_expr.get("right")))
                    spec_py = _ast_to_py(t_args[1]) if len(t_args) > 1 else None
                    pt = _spec_to_type(spec_py) if isinstance(spec_py, Mapping) else types.ANY
                    default_val: abt.Val | None = None
                    if not (isinstance(if_f, Mapping) and if_f.get("k") == "Call" and if_f.get("method") == "error"):
                        default_val = _py_to_val(_ast_to_py(if_f), pt)
                    elif iname in companion_params:
                        default_val = decode_nextflow(companion_params[iname], pt)
                    in_specs.append((iname, pt, default_val))
        elif expr.get("k") == "Call" and expr.get("implicit_this"):
            mname = str(expr.get("method") or "")
            cargs = expr.get("args", {}).get("items", ())
            if mname.startswith("_wf_") and mname in wfs_by_name and cargs:
                if isinstance(cargs[0], Mapping) and cargs[0].get("name") == "_ch_root_act":
                    root_call_name = mname

    if root_call_name is None:
        return None

    base_dir = Path(str(mod.get("path") or ".")).parent
    procs_by_name = {str(p["name"]): p for p in mod.get("processes", ())}
    fns_by_name = {str(f["name"]): f for f in mod.get("functions", ())}
    input_decls = tuple(abt.PortDecl(n, t, d) for n, t, d in in_specs)
    wf = _reconstruct_wf_def(
        wfs_by_name[root_call_name],
        root_call_name.removeprefix("_wf_"),
        input_decls,
        procs_by_name,
        fns_by_name,
        wfs_by_name,
        base_dir,
    )
    return wf if statics.check_workflow(wf).ok else None
