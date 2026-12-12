"""Tier-2 opaque Nextflow DSL2 process, subworkflow, and multi-file module bundler."""
from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
from typing import Any

from sophios.doors.protocols import sanitize_ident
from sophios.kernel import abt, statics, types

__all__ = [
    "BRACE_PATH_OUT_T",
    "META_VAL_T",
    "OPAQUE_PATH_OPT_T",
    "BRACE_GLOB_RE",
    "build_module_bundle",
    "is_always_true_when",
    "lower_opaque_workflow",
]

BRACE_GLOB_RE = re.compile(r"\{[^}]*,[^}]*\}")
_WORKFLOW_HDR_RE = re.compile(r"^\s*workflow\s*\{")
_MAIN_LABEL_RE = re.compile(r"(?m)^(\s*)main\s*:")
_PUBLISH_LABEL_RE = re.compile(r"(?m)^(\s*)publish\s*:")

META_VAL_T = types.MapT(types.SumT({"Bool": types.BOOL, "Int": types.INT, "String": types.STRING}))
OPAQUE_PATH_OPT_T = types.opt_t(
    types.SumT({"Dir": types.DirT(), "File": types.FileT(), "List": types.ListT(types.FileT())})
)
BRACE_PATH_OUT_T = types.SumT({"File": types.FileT(), "List": types.ListT(types.FileT())})


def is_always_true_when(when_ast: Any) -> bool:
    """Return True iff `when_ast` is absent or matches nf-core's `task.ext.when == null || task.ext.when`."""
    if when_ast is None:
        return True
    if not isinstance(when_ast, Mapping):
        return False
    if when_ast.get("k") == "BinaryExpression" and when_ast.get("op") == "||":
        right = when_ast.get("right") or {}
        if _is_task_ext_when(right):
            return True
    return False


def _is_task_ext_when(node: Mapping[str, Any]) -> bool:
    if node.get("k") != "Prop":
        return False
    p1 = node.get("prop") or {}
    obj = node.get("obj") or {}
    if p1.get("v") != "when" or obj.get("k") != "Prop":
        return False
    p2 = obj.get("prop") or {}
    root = obj.get("obj") or {}
    return p2.get("v") == "ext" and root.get("k") == "Var" and root.get("name") == "task"


def _find_bin_files(start_dir: Path, stop_dir: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return the text files of the nearest `bin/` folder and the names of its files that are not text."""
    cur = start_dir.resolve()
    limit = stop_dir.resolve()
    candidates = [cur]
    while cur != limit and limit in cur.parents:
        cur = cur.parent
        candidates.append(cur)
    if limit.name in ("modules", "subworkflows"):
        candidates.append(limit.parent)
    for anc in candidates:
        bin_dir = anc / "bin"
        if bin_dir.is_dir():
            out: dict[str, str] = {}
            binaries: list[str] = []
            for child in sorted(bin_dir.rglob("*")):
                if child.is_file():
                    rel = "bin/" + child.relative_to(bin_dir).as_posix()
                    try:
                        out[rel] = child.read_text(encoding="utf-8")
                    except UnicodeDecodeError:
                        binaries.append(child.name)
            if out or binaries:
                return out, tuple(binaries)
    return {}, ()


def build_module_bundle(
    modules: Mapping[str, Mapping[str, Any]], entry_path: str
) -> tuple[str, dict[str, str], dict[str, str], tuple[str, ...]]:
    """Collect transitive `.nf` module files under `opaque_nf/`, the project `bin/` scripts, and binary names."""
    paths = [Path(p).resolve() for p in modules]
    common = Path(os.path.commonpath([str(p) for p in paths]))
    tree_root = common.parent if common.is_file() else common
    mod_files: dict[str, str] = {}
    for mp in sorted(paths):
        rel = "opaque_nf/" + mp.relative_to(tree_root).as_posix()
        mod_files[rel] = mp.read_text(encoding="utf-8")
    entry_rel = "opaque_nf/" + Path(entry_path).resolve().relative_to(tree_root).as_posix()
    bin_files, bin_binaries = _find_bin_files(Path(entry_path).resolve().parent, tree_root)
    return entry_rel, mod_files, bin_files, bin_binaries


def _collect_param_refs(node: Any, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _collect_param_refs(item, out)
        return
    if not isinstance(node, Mapping):
        return
    if (
        node.get("k") == "Prop"
        and (node.get("obj") or {}).get("k") == "Var"
        and (node.get("obj") or {}).get("name") == "params"
        and isinstance((node.get("prop") or {}).get("v"), str)
    ):
        pname = str(node["prop"]["v"])
        if pname not in out:
            out.append(pname)
    for val in node.values():
        if isinstance(val, (Mapping, list)):
            _collect_param_refs(val, out)


def _rewrite_entry_module_as_subworkflow(
    src_text: str, wf_node: Mapping[str, Any], output_block: Mapping[str, Any] | None, entry_name: str
) -> tuple[str, list[str]]:
    lines = src_text.splitlines()
    start = max(0, int(wf_node.get("line") or 1) - 1)
    end = min(len(lines), int(wf_node.get("end_line") or len(lines)))
    wf_body = "\n".join(lines[start:end])
    wf_body = _WORKFLOW_HDR_RE.sub(f"workflow {entry_name} {{", wf_body, count=1)
    if not _MAIN_LABEL_RE.search(wf_body):
        wf_body = wf_body.replace(f"workflow {entry_name} {{", f"workflow {entry_name} {{\n    main:", 1)

    emitted_names: list[str] = []
    for st in wf_node.get("publishers") or ():
        expr = st.get("expr") or {}
        if expr.get("k") == "AssignmentExpression" and (expr.get("left") or {}).get("k") == "Var":
            emitted_names.append(str(expr["left"]["name"]))
        elif expr.get("k") == "Var":
            emitted_names.append(str(expr["name"]))

    if _PUBLISH_LABEL_RE.search(wf_body):
        wf_body = _PUBLISH_LABEL_RE.sub(r"\1emit:", wf_body, count=1)
    elif not emitted_names:
        last_brace = wf_body.rfind("}")
        wf_body = wf_body[:last_brace] + "    emit:\n    _done = Channel.value('ok')\n}"
        emitted_names = ["_done"]

    prefix = "\n".join(lines[:start])
    suffix_lines = lines[end:]
    if output_block is not None:
        block_start = int(output_block["line"]) - 1 - end
        block_end = int(output_block["end_line"]) - end
        suffix_lines = suffix_lines[:block_start] + suffix_lines[block_end:]
    suffix = "\n".join(suffix_lines)
    return "\n\n".join(part for part in (prefix.strip(), wf_body.strip(), suffix.strip()) if part) + "\n", emitted_names


def _trace_callee_output(
    expr: Mapping[str, Any],
    local_vars: Mapping[str, Mapping[str, Any]],
    resolve_callable: Callable[[str], Any],
    depth: int = 0,
) -> tuple[types.Type, dict[str, Any]] | None:
    if depth > 5 or not isinstance(expr, Mapping):
        return None
    kind = expr.get("k")
    if kind == "Var":
        vname = str(expr.get("name") or "")
        if vname in local_vars:
            return _trace_callee_output(local_vars[vname], local_vars, resolve_callable, depth + 1)
        return None
    if kind == "Call" and expr.get("implicit_this"):
        callee = resolve_callable(str(expr.get("method") or ""))
        if callee is not None and not isinstance(callee, abt.Workflow):
            task = callee.task
            if len(task.outputs) == 1:
                only = task.outputs[0]
                raw_abi = (
                    dict(task.payload["out_abi"][0])
                    if isinstance(task, abt.OpaqueTask)
                    and isinstance(task.payload, Mapping)
                    and isinstance(task.payload.get("out_abi"), list)
                    and task.payload["out_abi"]
                    else {"k": "auto", "optional": False}
                )
                return only.typ, raw_abi
    if kind == "Prop":
        obj = expr.get("obj") or {}
        prop = (expr.get("prop") or {}).get("v")
        if (
            isinstance(prop, str)
            and obj.get("k") == "Prop"
            and (obj.get("prop") or {}).get("v") == "out"
            and (obj.get("obj") or {}).get("k") == "Var"
        ):
            cname = str(obj["obj"]["name"])
            callee = resolve_callable(cname)
            if callee is None:
                return None
            if isinstance(callee, abt.Workflow):
                checked = statics.check_workflow(callee)
                if prop in checked.output_types:
                    return checked.output_types[prop], {"k": "auto", "optional": False}
            else:
                task = callee.task
                for o_idx, out in enumerate(task.outputs):
                    if out.name == prop:
                        if (
                            isinstance(task, abt.OpaqueTask)
                            and isinstance(task.payload, Mapping)
                            and isinstance(task.payload.get("out_abi"), list)
                            and o_idx < len(task.payload["out_abi"])
                        ):
                            return out.typ, dict(task.payload["out_abi"][o_idx])
                        return out.typ, {"k": "auto", "optional": False}
    return None


def lower_opaque_workflow(
    *,
    modules: Mapping[str, Mapping[str, Any]],
    mod_path: str,
    wf_node: Mapping[str, Any],
    wf_name: str,
    param_types: Mapping[str, types.Type],
    param_defaults: Mapping[str, Any],
    companion_container: str | None,
    py_default_to_val: Callable[[Any, types.Type], abt.Val | None],
    resolve_callable: Callable[[str], Any],
) -> abt.OpaqueTask | abt.Workflow:
    """Wrap a non-portable DSL2 subworkflow or entry workflow as an `OpaqueTask('nextflow', is_workflow=True)`."""
    is_entry = bool(wf_node.get("entry"))
    entry_rel, mod_files, bin_files, _ = build_module_bundle(modules, mod_path)

    local_vars: dict[str, Mapping[str, Any]] = {}
    direct_calls: list[tuple[str, list[Mapping[str, Any]]]] = []
    for st in wf_node.get("main") or ():
        expr = st.get("expr") or {}
        ek = expr.get("k")
        if ek in ("AssignmentExpression", "DeclarationExpression"):
            lhs = expr.get("left") or {}
            rhs = expr.get("right") or {}
            if lhs.get("k") == "Var" and isinstance(rhs, Mapping):
                local_vars[str(lhs["name"])] = rhs
                if rhs.get("k") == "Call" and rhs.get("implicit_this"):
                    items = [a for a in (rhs.get("args") or {}).get("items", ())
                             if isinstance(a, Mapping) and a.get("k") != "NamedArgs"]
                    direct_calls.append((str(rhs.get("method") or ""), items))
        elif ek == "Call" and expr.get("implicit_this"):
            items = [a for a in (expr.get("args") or {}).get("items", ())
                     if isinstance(a, Mapping) and a.get("k") != "NamedArgs"]
            direct_calls.append((str(expr.get("method") or ""), items))

    has_any_container = bool(companion_container)
    for mp_mod in modules.values():
        for p in mp_mod.get("processes") or ():
            for dst in p.get("directives") or ():
                dexpr = dst.get("expr") or {}
                if dexpr.get("k") == "Call" and dexpr.get("method") == "container":
                    has_any_container = True

    inputs: list[abt.PortDecl] = []
    in_abi: list[dict[str, Any]] = []
    used_port_names: set[str] = set()

    def unique_port(base: str) -> str:
        cand = sanitize_ident(base)
        if cand not in used_port_names:
            used_port_names.add(cand)
            return cand
        seq = 2
        while f"{cand}_{seq}" in used_port_names:
            seq += 1
        final = f"{cand}_{seq}"
        used_port_names.add(final)
        return final

    if not is_entry:
        entry_name = str(wf_node["name"])
        for tparam in wf_node.get("takes") or ():
            tname = str(tparam["name"])
            matched_abi: dict[str, Any] | None = None
            matched_ports: list[abt.PortDecl] = []
            for callee_name, cargs in direct_calls:
                for arg_idx, arg_node in enumerate(cargs):
                    if arg_node.get("k") == "Var" and arg_node.get("name") == tname:
                        callee = resolve_callable(callee_name)
                        if callee is not None and not isinstance(callee, abt.Workflow):
                            ctask = callee.task
                            if (
                                isinstance(ctask, abt.OpaqueTask)
                                and isinstance(ctask.payload, Mapping)
                                and isinstance(ctask.payload.get("in_abi"), list)
                                and arg_idx < len(ctask.payload["in_abi"])
                            ):
                                raw_cabi = ctask.payload["in_abi"][arg_idx]
                                port_lookup = {p.name: p for p in ctask.inputs}
                                if raw_cabi.get("k") == "tuple":
                                    new_items: list[dict[str, Any]] = []
                                    for it in raw_cabi["items"]:
                                        orig_p = port_lookup[str(it["port"])]
                                        np_name = unique_port(orig_p.name)
                                        matched_ports.append(abt.PortDecl(np_name, orig_p.typ, orig_p.default))
                                        new_items.append({**it, "port": np_name})
                                    matched_abi = {"k": "tuple", "items": new_items}
                                else:
                                    orig_p = port_lookup[str(raw_cabi["port"])]
                                    np_name = unique_port(tname)
                                    matched_ports.append(abt.PortDecl(np_name, orig_p.typ, orig_p.default))
                                    matched_abi = {**raw_cabi, "port": np_name}
                                break
                            elif arg_idx < len(callee.channel_groups) and len(callee.channel_groups[arg_idx]) == 1:
                                port_name = callee.channel_groups[arg_idx][0]
                                orig_p = next(p for p in ctask.inputs if p.name == port_name)
                                np_name = unique_port(tname)
                                matched_ports.append(abt.PortDecl(np_name, orig_p.typ, orig_p.default))
                                kind_k = "path" if isinstance(orig_p.typ, (types.FileT, types.DirT)) else "val"
                                matched_abi = {"k": kind_k, "port": np_name}
                                break
                if matched_abi is not None:
                    break
            if matched_abi is not None:
                inputs.extend(matched_ports)
                in_abi.append(matched_abi)
            else:
                np_name = unique_port(tname)
                pt = param_types.get(tname, types.ANY)
                inputs.append(abt.PortDecl(np_name, pt))
                in_abi.append({"k": "val", "port": np_name})

        outputs: list[abt.OutputDecl] = []
        out_abi: list[dict[str, Any]] = []
        raw_emits = wf_node.get("emits") or ()
        for e_idx, st in enumerate(raw_emits):
            expr = st.get("expr") or {}
            if expr.get("k") == "AssignmentExpression" and (expr.get("left") or {}).get("k") == "Var":
                oname = str(expr["left"]["name"])
                rhs = expr.get("right") or {}
                emit_key: str | None = oname
            elif expr.get("k") == "Var":
                oname = str(expr["name"])
                rhs = expr
                emit_key = oname if len(raw_emits) > 1 else None
            else:
                oname = f"out_{e_idx}"
                rhs = expr
                emit_key = None
            traced = _trace_callee_output(rhs, local_vars, resolve_callable)
            if traced is not None:
                ot, t_abi = traced
                out_abi.append({**t_abi, "emit": emit_key, "idx": e_idx})
                outputs.append(abt.OutputDecl(oname, ot))
            else:
                out_abi.append({"k": "val", "emit": emit_key, "idx": e_idx, "optional": False})
                outputs.append(abt.OutputDecl(oname, types.ANY))

        payload: dict[str, Any] = {
            "text": str(wf_node.get("raw_source") or ""),
            "is_workflow": True,
            "scatter_safe": False,
            "has_container": has_any_container,
            "entry_name": entry_name,
            "entry_rel": entry_rel,
            "module_files": mod_files,
            "in_abi": in_abi,
            "out_abi": out_abi,
            "total_nf_outputs": len(outputs),
            "path": f"{mod_path}#{entry_name}",
        }
        if bin_files:
            payload["bin_files"] = bin_files
        if companion_container:
            payload["process_container"] = companion_container
        return abt.OpaqueTask(wf_name, "nextflow", payload, tuple(inputs), tuple(outputs))

    # Entry workflow fallback: rewrite `workflow {}` in the bundled entry copy as `workflow _SOPHIOS_ENTRY`
    param_order: list[str] = list(param_types.keys())
    _collect_param_refs(wf_node, param_order)
    for k in param_defaults:
        if k not in param_order:
            param_order.append(k)

    base_dir = Path(mod_path).resolve().parent
    for pname in param_order:
        raw_def = param_defaults.get(pname)
        pt = param_types.get(pname, types.STRING)
        if isinstance(raw_def, str) and "${projectDir}" in raw_def:
            expanded = raw_def.replace("${projectDir}", str(base_dir))
            raw_def = expanded
            cand_p = Path(expanded)
            if cand_p.is_dir():
                pt = types.DirT()
            elif cand_p.is_file():
                pt = types.FileT()
        elif raw_def is None and pname not in param_types:
            pt = types.STRING
        def_val = py_default_to_val(raw_def, pt) if raw_def is not None else None
        np_name = unique_port(pname)
        inputs.append(abt.PortDecl(np_name, pt, def_val))

    entry_sub_name = "_SOPHIOS_ENTRY"
    rewritten_src, pub_names = _rewrite_entry_module_as_subworkflow(
        mod_files[entry_rel], wf_node, modules[mod_path].get("output_block"), entry_sub_name
    )
    mod_files[entry_rel] = rewritten_src

    pub_stmts = wf_node.get("publishers") or ()
    outputs = []
    out_abi = []
    for e_idx, oname in enumerate(pub_names):
        rhs_node: Mapping[str, Any] = {}
        if e_idx < len(pub_stmts):
            st_e = pub_stmts[e_idx].get("expr") or {}
            rhs_node = (st_e.get("right") or {}) if st_e.get("k") == "AssignmentExpression" else st_e
        traced = _trace_callee_output(rhs_node, local_vars, resolve_callable)
        if traced is not None:
            ot, t_abi = traced
            out_abi.append({**t_abi, "emit": oname, "idx": e_idx})
            outputs.append(abt.OutputDecl(oname, ot))
        else:
            out_abi.append({"k": "val", "emit": oname, "idx": e_idx, "optional": False})
            outputs.append(abt.OutputDecl(oname, types.ANY))

    payload = {
        "text": rewritten_src,
        "is_workflow": True,
        "scatter_safe": False,
        "has_container": has_any_container,
        "entry_name": entry_sub_name,
        "entry_rel": entry_rel,
        "module_files": mod_files,
        "in_abi": in_abi,
        "out_abi": out_abi,
        "total_nf_outputs": len(outputs),
    }
    if bin_files:
        payload["bin_files"] = bin_files
    if companion_container:
        payload["process_container"] = companion_container
    payload["path"] = mod_path
    op_task = abt.OpaqueTask(wf_name, "nextflow", payload, tuple(inputs), tuple(outputs))
    call_args = tuple((p.name, abt.Var(p.name)) for p in inputs)
    wf_outs = tuple((o.name, abt.FieldExpr(abt.Var("entry"), o.name)) for o in outputs)
    return abt.Workflow(
        wf_name,
        tuple(inputs),
        (abt.Binding("entry", abt.CallExpr(op_task, call_args), abt.StepMeta("entry")),),
        wf_outs,
    )
