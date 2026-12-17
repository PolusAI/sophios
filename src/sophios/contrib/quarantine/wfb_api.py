"""REST API compiling Workflow Builder (WFB) JSON payloads through `sophios.surface` (0.2.0 `.wic`)."""
import copy
import io
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from ruamel.yaml import YAML
import uvicorn

from sophios import config as sophios_config, diagnostics, driver
from sophios.contrib.quarantine import converter
from sophios.doors.cwl import CwlImporter
from sophios.doors.protocols import sanitize_ident
from sophios.kernel import abt, types
from sophios.runtime._bundle import inline_cwl_artifact, lower_for_runtime, runner_job_inputs
from sophios.surface import syntax, wic

type Json = dict[str, Any]

app = FastAPI()

origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class _Tagged:
    __slots__ = ("tag", "value")

    def __init__(self, tag: str, value: Any) -> None:
        self.tag = tag
        self.value = value


def _dump_wic_tagged(obj: Any) -> str:
    dumper = YAML()

    def _represent_tagged(representer: Any, item: _Tagged) -> Any:
        node = representer.represent_data(item.value)
        node.tag = item.tag
        return node

    dumper.representer.add_representer(_Tagged, _represent_tagged)
    buf = io.StringIO()
    dumper.dump(obj, buf)
    return buf.getvalue()


def _config_search_dirs(project_config: Json) -> tuple[list[Path], dict[str, list[Path]]]:
    ns_dirs: dict[str, list[Path]] = {}
    flat: list[Path] = []
    for section in ("search_paths_cwl", "search_paths_wic"):
        raw_sec = project_config.get(section) or {}
        if isinstance(raw_sec, dict):
            for ns, paths in raw_sec.items():
                if isinstance(paths, list):
                    for raw_p in paths:
                        p = Path(str(raw_p))
                        if p.is_dir():
                            ns_dirs.setdefault(str(ns), []).append(p)
                            if ns == "global":
                                flat.append(p)
    return flat, ns_dirs


class _WfbResolver:
    """Resolve inline WFB CWL tasks plus `.cwl`/`.wic` adapters from `CompositeResolver`."""

    def __init__(self, inner: driver.CompositeResolver, inline_tasks: dict[str, abt.Task]) -> None:
        self._inner = inner
        self._inline = inline_tasks

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        if ref in self._inline:
            return self._inline[ref], ()
        if not Path(ref).suffix:
            cwl_obj, cwl_ds = self._inner.resolve(f"{ref}.cwl", span)
            if cwl_obj is not None:
                return cwl_obj, cwl_ds
        return self._inner.resolve(ref, span)


def _wfb_entries(workflow_temp: Json, wkflw_name: str) -> list[tuple[str, Json]]:
    if workflow_temp.get("class") == "CommandLineTool":
        step_id = str(workflow_temp.get("id") or wkflw_name)
        return [(step_id, {"run": workflow_temp})]
    raw_steps = workflow_temp.get("steps")
    if isinstance(raw_steps, dict):
        return [(str(k), v) for k, v in raw_steps.items()]
    if isinstance(raw_steps, list):
        return [(str(step["id"]), step) for step in raw_steps]
    return []


def _wfb_to_v02_doc(
    entries: list[tuple[str, Json]],
    wkflw_name: str,
    resolver: driver.CompositeResolver,
) -> tuple[Json, dict[str, abt.Task], dict[str, str]]:
    """Build a 0.2.0 `.wic` document, inline CWL task table, and `kern_step_id -> WFB_step_id` map."""
    counts: dict[str, int] = {}
    for raw_id, _ in entries:
        counts[raw_id] = counts.get(raw_id, 0) + 1

    cwl_imp = CwlImporter()
    inline_tasks: dict[str, abt.Task] = {}
    renames: dict[str, str] = {}
    steps_v02: dict[str, Json] = {}
    anchor_map: dict[str, str] = {}

    for idx, (raw_id, step) in enumerate(entries, start=1):
        kern_id = f"s{idx}_{sanitize_ident(raw_id)}"
        renames[kern_id] = f"{raw_id}@{idx}" if counts[raw_id] > 1 else raw_id

        raw_run = step.get("run")
        if isinstance(raw_run, dict):
            task_key = f"__wfb_inline_{idx}"
            yaml_text = syntax.dump_yaml(dict(raw_run))
            loaded, ds = cwl_imp.load_string(yaml_text, sanitize_ident(raw_id), base_dir=Path.cwd())
            if loaded is None or any(d.severity is diagnostics.Severity.ERROR for d in ds):
                raise diagnostics.SophiosError(ds)
            assert isinstance(loaded, (abt.ExecTask, abt.ScriptTask, abt.OpaqueTask, abt.CodeTask))
            inline_tasks[task_key] = loaded
            run_ref = task_key
            target: abt.Task | abt.Workflow | None = loaded
        else:
            run_ref = str(raw_run) if isinstance(raw_run, str) else raw_id
            wfb_res = _WfbResolver(resolver, inline_tasks)
            target, _ = wfb_res.resolve(run_ref)

        port_types = {p.name: p.typ for p in target.inputs} if target is not None else {}

        def _fit_val(raw_val: Any, port_name: str) -> Any:
            pt = port_types.get(port_name)
            base_t = types.opt_elem(pt) if pt is not None else None
            eff_t = base_t if base_t is not None else pt
            if eff_t == types.FLOAT and isinstance(raw_val, int) and not isinstance(raw_val, bool):
                return float(raw_val)
            return raw_val

        step_body: Json = {"run": run_ref}
        raw_in = step.get("in")
        if isinstance(raw_in, dict):
            clean_in: dict[str, Any] = {}
            for k, v in raw_in.items():
                if isinstance(v, dict) and set(v) == {"wic_alias"}:
                    alias = str(v["wic_alias"])
                    clean_in[k] = _Tagged("!*", anchor_map.get(alias, sanitize_ident(alias)))
                elif isinstance(v, dict) and set(v) == {"wic_inline_input"}:
                    inner = v["wic_inline_input"]
                    if inner == "" and k in port_types and types.is_opt(port_types[k]):
                        continue
                    clean_in[k] = _Tagged("!ii", _fit_val(inner, k))
                elif v == "" and k in port_types and types.is_opt(port_types[k]):
                    continue
                else:
                    clean_in[k] = _fit_val(v, k)
            if clean_in:
                step_body["in"] = clean_in

        raw_out = step.get("out")
        if isinstance(raw_out, list):
            clean_out: dict[str, Any] = {}
            for entry in raw_out:
                if isinstance(entry, dict):
                    for k, v in entry.items():
                        if isinstance(v, dict) and set(v) == {"wic_anchor"}:
                            raw_anchor = str(v["wic_anchor"])
                            ident = sanitize_ident(raw_anchor)
                            anchor_map[raw_anchor] = ident
                            clean_out[k] = _Tagged("!&", ident)
            if clean_out:
                step_body["out"] = clean_out

        steps_v02[kern_id] = step_body

    return {"workflow": wkflw_name, "steps": steps_v02}, inline_tasks, renames


def _rewrite_step_source(raw: Any, renames: dict[str, str]) -> Any:
    match raw:
        case str() if "/" in raw:
            step_id, port = raw.split("/", 1)
            return f"{renames[step_id]}/{port}" if step_id in renames else raw
        case list():
            return [_rewrite_step_source(it, renames) for it in raw]
        case dict():
            return {k: _rewrite_step_source(v, renames) for k, v in raw.items()}
        case _:
            return raw


def _apply_step_renames(cwl_tree: Json, renames: dict[str, str]) -> None:
    raw_steps = cwl_tree.get("steps")
    steps_dict: dict[str, Any] = {}
    if isinstance(raw_steps, list):
        for step in raw_steps:
            step_copy = copy.deepcopy(step)
            old_id = str(step_copy.pop("id"))
            new_id = renames.get(old_id, old_id)
            if "in" in step_copy:
                step_copy["in"] = _rewrite_step_source(step_copy["in"], renames)
            steps_dict[new_id] = step_copy
        cwl_tree["steps"] = steps_dict
    elif isinstance(raw_steps, dict):
        for old_id, step in raw_steps.items():
            step_copy = copy.deepcopy(step)
            new_id = renames.get(str(old_id), str(old_id))
            if "in" in step_copy:
                step_copy["in"] = _rewrite_step_source(step_copy["in"], renames)
            steps_dict[new_id] = step_copy
        cwl_tree["steps"] = steps_dict

    raw_outputs = cwl_tree.get("outputs")
    if isinstance(raw_outputs, (dict, list)):
        cwl_tree["outputs"] = _rewrite_step_source(raw_outputs, renames)


@app.get("/", status_code=status.HTTP_200_OK)
async def root() -> Json:
    """Health/info route."""
    return {"message": "The api has 1 route: compile"}


@app.post("/compile")
async def compile_wf(request: Request) -> Json:
    """Compile an incoming WFB payload into an inlined CWL workflow + `cwlJobInputs` JSON payload."""
    req: Json = await request.json()
    req = converter.update_payload_missing_inputs_outputs(req)
    wfb_payload = converter.raw_wfb_to_lean_wfb(req)
    workflow_temp = copy.deepcopy(converter.wfb_to_wic(wfb_payload, req["plugins"]))
    wkflw_name = "workflow_"

    project_config = sophios_config.load_config()
    search_dirs, namespace_dirs = _config_search_dirs(project_config)
    base_resolver = driver.CompositeResolver(
        base_dir=Path.cwd(),
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
    )
    entries = _wfb_entries(workflow_temp, wkflw_name)
    v02_doc, inline_tasks, renames = _wfb_to_v02_doc(entries, wkflw_name, base_resolver)
    wic_text = _dump_wic_tagged(v02_doc)

    obj, stage12_diags = wic.from_wic(
        wic_text,
        resolver=_WfbResolver(base_resolver, inline_tasks),
        path=str(Path.cwd() / f"{wkflw_name}.wic"),
    )
    if obj is None or any(d.severity is diagnostics.Severity.ERROR for d in stage12_diags) or not isinstance(obj, abt.Workflow):
        raise diagnostics.SophiosError(stage12_diags)

    lowered = lower_for_runtime(obj, target="cwl")
    cwl_tree_run, _ = inline_cwl_artifact(lowered.artifact)
    yaml_inputs = runner_job_inputs(lowered.bound_inputs, lowered.output_targets)
    _apply_step_renames(cwl_tree_run, renames)

    compute_workflow: Json = {
        "name": wkflw_name,
        "cwlJobInputs": yaml_inputs,
        **cwl_tree_run,
        "retval": "0",
    }
    return compute_workflow


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=3000)
