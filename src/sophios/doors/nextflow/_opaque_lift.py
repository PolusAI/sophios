"""Opaque Nextflow DSL2 process, subworkflow, and multi-file module bundler."""
from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
from typing import Any

from sophios.kernel import abt, statics, types
from .codec import alloc_ident

__all__ = [
    "BRACE_PATH_OUT_T",
    "META_VAL_T",
    "OPAQUE_PATH_OPT_T",
    "BRACE_GLOB_RE",
    "build_module_bundle",
    "is_always_true_when",
    "lower_opaque_workflow",
    "wrap_opaque_workflow",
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


def wrap_opaque_workflow(wf_name: str, step_id: str, task: abt.OpaqueTask) -> abt.Workflow:
    """Wrap an `OpaqueTask` in a single-step `Workflow` exposing its inputs and outputs."""
    call_args = tuple((p.name, abt.Var(p.name)) for p in task.inputs)
    wf_outs = tuple((o.name, abt.FieldExpr(abt.Var(step_id), o.name)) for o in task.outputs)
    return abt.Workflow(
        wf_name,
        task.inputs,
        (abt.Binding(step_id, abt.CallExpr(task, call_args), abt.StepMeta(step_id)),),
        wf_outs,
    )


def _task_abi(task: abt.Task, key: str, idx: int) -> dict[str, Any] | None:
    if isinstance(task, abt.OpaqueTask) and isinstance(task.payload, Mapping):
        abis = task.payload.get(key)
        if isinstance(abis, list) and idx < len(abis):
            return dict(abis[idx])
    return None


def is_always_true_when(when_ast: Any) -> bool:
    """Return True iff `when_ast` is absent or matches nf-core's `task.ext.when == null || task.ext.when`."""
    if when_ast is None:
        return True
    match when_ast:
        case {
            "k": "BinaryExpression",
            "op": "||",
            "right": {
                "k": "Prop",
                "prop": {"v": "when"},
                "obj": {"k": "Prop", "prop": {"v": "ext"}, "obj": {"k": "Var", "name": "task"}},
            },
        }:
            return True
        case _:
            return False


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
        if not bin_dir.is_dir():
            continue
        out: dict[str, str] = {}
        binaries: list[str] = []
        for child in sorted(bin_dir.rglob("*")):
            if not child.is_file():
                continue
            try:
                out["bin/" + child.relative_to(bin_dir).as_posix()] = child.read_text(encoding="utf-8")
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
    mod_files = {
        "opaque_nf/" + mp.relative_to(tree_root).as_posix(): mp.read_text(encoding="utf-8")
        for mp in sorted(paths)
    }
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
    match node:
        case {"k": "Prop", "obj": {"k": "Var", "name": "params"}, "prop": {"v": str() as pname}}:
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
    wf_body = _WORKFLOW_HDR_RE.sub(f"workflow {entry_name} {{", "\n".join(lines[start:end]), count=1)
    if not _MAIN_LABEL_RE.search(wf_body):
        wf_body = wf_body.replace(f"workflow {entry_name} {{", f"workflow {entry_name} {{\n    main:", 1)

    emitted_names: list[str] = []
    for st in wf_node.get("publishers") or ():
        match st.get("expr"):
            case {"k": "AssignmentExpression", "left": {"k": "Var", "name": name}} | {"k": "Var", "name": name}:
                emitted_names.append(str(name))

    if _PUBLISH_LABEL_RE.search(wf_body):
        wf_body = _PUBLISH_LABEL_RE.sub(r"\1emit:", wf_body, count=1)
    elif not emitted_names:
        last_brace = wf_body.rfind("}")
        wf_body = wf_body[:last_brace] + "    emit:\n    _done = Channel.value('ok')\n}"
        emitted_names = ["_done"]

    suffix_lines = lines[end:]
    if output_block is not None:
        block_start = int(output_block["line"]) - 1 - end
        block_end = int(output_block["end_line"]) - end
        suffix_lines = suffix_lines[:block_start] + suffix_lines[block_end:]
    parts = ("\n".join(lines[:start]).strip(), wf_body.strip(), "\n".join(suffix_lines).strip())
    return "\n\n".join(p for p in parts if p) + "\n", emitted_names


def _trace_callee_output(
    expr: Mapping[str, Any],
    local_vars: Mapping[str, Mapping[str, Any]],
    resolve_callable: Callable[[str], Any],
    depth: int = 0,
) -> tuple[types.Type, dict[str, Any]] | None:
    if depth > 5 or not isinstance(expr, Mapping):
        return None
    default_abi = {"k": "auto", "optional": False}
    match expr:
        case {"k": "Var", "name": name} if str(name) in local_vars:
            return _trace_callee_output(local_vars[str(name)], local_vars, resolve_callable, depth + 1)
        case {"k": "Call", "implicit_this": True, "method": method}:
            callee = resolve_callable(str(method))
            if callee is not None and not isinstance(callee, abt.Workflow) and len(callee.task.outputs) == 1:
                only = callee.task.outputs[0]
                return only.typ, (_task_abi(callee.task, "out_abi", 0) or default_abi)
        case {
            "k": "Prop",
            "prop": {"v": str() as prop},
            "obj": {"k": "Prop", "prop": {"v": "out"}, "obj": {"k": "Var", "name": cname}},
        }:
            callee = resolve_callable(str(cname))
            if callee is None:
                return None
            if isinstance(callee, abt.Workflow):
                checked = statics.check_workflow(callee)
                if prop in checked.output_types:
                    return checked.output_types[prop], default_abi
                return None
            for o_idx, out in enumerate(callee.task.outputs):
                if out.name == prop:
                    return out.typ, (_task_abi(callee.task, "out_abi", o_idx) or default_abi)
    return None


def _match_take_abi(
    tname: str,
    direct_calls: list[tuple[str, list[Mapping[str, Any]]]],
    resolve_callable: Callable[[str], Any],
    used_port_names: set[str],
) -> tuple[list[abt.PortDecl], dict[str, Any]] | None:
    for callee_name, cargs in direct_calls:
        for arg_idx, arg_node in enumerate(cargs):
            if arg_node.get("k") != "Var" or arg_node.get("name") != tname:
                continue
            callee = resolve_callable(callee_name)
            if callee is None or isinstance(callee, abt.Workflow):
                continue
            ctask = callee.task
            raw_cabi = _task_abi(ctask, "in_abi", arg_idx)
            if raw_cabi is not None:
                port_lookup = {p.name: p for p in ctask.inputs}
                if raw_cabi.get("k") == "tuple":
                    ports: list[abt.PortDecl] = []
                    new_items: list[dict[str, Any]] = []
                    for it in raw_cabi["items"]:
                        orig_p = port_lookup[str(it["port"])]
                        np_name = alloc_ident(orig_p.name, used_port_names)
                        ports.append(abt.PortDecl(np_name, orig_p.typ, orig_p.default))
                        new_items.append({**it, "port": np_name})
                    return ports, {"k": "tuple", "items": new_items}
                orig_p = port_lookup[str(raw_cabi["port"])]
                np_name = alloc_ident(tname, used_port_names)
                return [abt.PortDecl(np_name, orig_p.typ, orig_p.default)], {**raw_cabi, "port": np_name}
            if arg_idx < len(callee.channel_groups) and len(callee.channel_groups[arg_idx]) == 1:
                port_name = callee.channel_groups[arg_idx][0]
                orig_p = next(p for p in ctask.inputs if p.name == port_name)
                np_name = alloc_ident(tname, used_port_names)
                kind_k = "path" if isinstance(orig_p.typ, (types.FileT, types.DirT)) else "val"
                return [abt.PortDecl(np_name, orig_p.typ, orig_p.default)], {"k": kind_k, "port": np_name}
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
        call_node: Mapping[str, Any] | None = None
        match st.get("expr"):
            case {
                "k": "AssignmentExpression" | "DeclarationExpression",
                "left": {"k": "Var", "name": vn},
                "right": Mapping() as rhs,
            }:
                local_vars[str(vn)] = rhs
                call_node = rhs
            case {"k": "Call"} as expr:
                call_node = expr
        if call_node is not None and call_node.get("k") == "Call" and call_node.get("implicit_this"):
            raw_args = (call_node.get("args") or {}).get("items", ())
            items = [a for a in raw_args if isinstance(a, Mapping) and a.get("k") != "NamedArgs"]
            direct_calls.append((str(call_node.get("method") or ""), items))

    has_any_container = bool(companion_container) or any(
        (dst.get("expr") or {}).get("k") == "Call" and (dst.get("expr") or {}).get("method") == "container"
        for mp_mod in modules.values()
        for p in mp_mod.get("processes") or ()
        for dst in p.get("directives") or ()
    )

    inputs: list[abt.PortDecl] = []
    in_abi: list[dict[str, Any]] = []
    used_port_names: set[str] = set()
    outputs: list[abt.OutputDecl] = []
    out_abi: list[dict[str, Any]] = []

    def _trace_out(rhs_node: Mapping[str, Any], oname: str, emit_key: str | None, e_idx: int) -> None:
        traced = _trace_callee_output(rhs_node, local_vars, resolve_callable)
        if traced is not None:
            ot, t_abi = traced
            out_abi.append({**t_abi, "emit": emit_key, "idx": e_idx})
            outputs.append(abt.OutputDecl(oname, ot))
        else:
            out_abi.append({"k": "val", "emit": emit_key, "idx": e_idx, "optional": False})
            outputs.append(abt.OutputDecl(oname, types.ANY))

    def _wf_payload(text: str, entry_name: str, path_label: str) -> dict[str, Any]:
        pl: dict[str, Any] = {
            "text": text,
            "is_workflow": True,
            "scatter_safe": False,
            "has_container": has_any_container,
            "entry_name": entry_name,
            "entry_rel": entry_rel,
            "module_files": mod_files,
            "in_abi": in_abi,
            "out_abi": out_abi,
            "total_nf_outputs": len(outputs),
            "path": path_label,
        }
        if bin_files:
            pl["bin_files"] = bin_files
        if companion_container:
            pl["process_container"] = companion_container
        return pl

    if not is_entry:
        entry_name = str(wf_node["name"])
        for tparam in wf_node.get("takes") or ():
            tname = str(tparam["name"])
            matched = _match_take_abi(tname, direct_calls, resolve_callable, used_port_names)
            if matched is not None:
                inputs.extend(matched[0])
                in_abi.append(matched[1])
            else:
                np_name = alloc_ident(tname, used_port_names)
                inputs.append(abt.PortDecl(np_name, param_types.get(tname, types.ANY)))
                in_abi.append({"k": "val", "port": np_name})

        raw_emits = wf_node.get("emits") or ()
        for e_idx, st in enumerate(raw_emits):
            match st.get("expr"):
                case {"k": "AssignmentExpression", "left": {"k": "Var", "name": name}, "right": rhs}:
                    oname = str(name)
                    _trace_out(rhs if isinstance(rhs, Mapping) else {}, oname, oname, e_idx)
                case {"k": "Var", "name": name} as expr:
                    oname = str(name)
                    _trace_out(expr, oname, oname if len(raw_emits) > 1 else None, e_idx)
                case expr:
                    _trace_out(expr if isinstance(expr, Mapping) else {}, f"out_{e_idx}", None, e_idx)

        payload = _wf_payload(str(wf_node.get("raw_source") or ""), entry_name, f"{mod_path}#{entry_name}")
        return abt.OpaqueTask(wf_name, "nextflow", payload, tuple(inputs), tuple(outputs))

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
            raw_def = raw_def.replace("${projectDir}", str(base_dir))
            cand_p = Path(raw_def)
            if cand_p.is_dir():
                pt = types.DirT()
            elif cand_p.is_file():
                pt = types.FileT()
        def_val = py_default_to_val(raw_def, pt) if raw_def is not None else None
        inputs.append(abt.PortDecl(alloc_ident(pname, used_port_names), pt, def_val))

    entry_sub_name = "_SOPHIOS_ENTRY"
    rewritten_src, pub_names = _rewrite_entry_module_as_subworkflow(
        mod_files[entry_rel], wf_node, modules[mod_path].get("output_block"), entry_sub_name
    )
    mod_files[entry_rel] = rewritten_src

    pub_stmts = wf_node.get("publishers") or ()
    for e_idx, oname in enumerate(pub_names):
        rhs_node: Mapping[str, Any] = {}
        if e_idx < len(pub_stmts):
            st_e = pub_stmts[e_idx].get("expr") or {}
            rhs_node = (st_e.get("right") or {}) if st_e.get("k") == "AssignmentExpression" else st_e
        _trace_out(rhs_node, oname, oname, e_idx)

    payload = _wf_payload(rewritten_src, entry_sub_name, mod_path)
    op_task = abt.OpaqueTask(wf_name, "nextflow", payload, tuple(inputs), tuple(outputs))
    return wrap_opaque_workflow(wf_name, "entry", op_task)
