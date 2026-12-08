"""REST API compiling Workflow Builder (WFB) JSON payloads through `sophios.driver`."""
import copy
from pathlib import Path
import sys
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import yaml

from sophios import config as sophios_config, diagnostics, driver
from sophios.contrib import converter
from sophios.doors import legacy
from sophios.kernel import abt
from sophios.runtime._bundle import inline_cwl_artifact, lower_for_runtime, runner_job_inputs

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
    def __init__(self, tag: str, value: Any) -> None:
        self.tag = tag
        self.value = value


class _WicTagDumper(yaml.SafeDumper):
    pass


def _represent_tagged(dumper: yaml.SafeDumper, item: _Tagged) -> yaml.Node:
    node = dumper.represent_data(item.value)
    node.tag = item.tag
    return node


_WicTagDumper.add_representer(_Tagged, _represent_tagged)


def _desugared_to_tagged(obj: Any) -> Any:
    if isinstance(obj, dict):
        if set(obj) == {"wic_anchor"}:
            return _Tagged("!&", obj["wic_anchor"])
        if set(obj) == {"wic_alias"}:
            return _Tagged("!*", obj["wic_alias"])
        if set(obj) == {"wic_inline_input"}:
            return _Tagged("!ii", _desugared_to_tagged(obj["wic_inline_input"]))
        return {k: _desugared_to_tagged(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_desugared_to_tagged(it) for it in obj]
    return obj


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


def _authored_step_renames(workflow: abt.Workflow) -> dict[str, str]:
    """Map emitted CWL step tags (`s1_touch`, `s2_append`) back to authored WFB step names (`touch`, `append@2`)."""
    counts: dict[str, int] = {}
    for b in workflow.bindings:
        origin = b.meta.origin
        if isinstance(origin, legacy.LegacyOrigin) and not origin.synthesized:
            counts[origin.authored_name] = counts.get(origin.authored_name, 0) + 1
    renames: dict[str, str] = {}
    for b in workflow.bindings:
        origin = b.meta.origin
        if isinstance(origin, legacy.LegacyOrigin) and not origin.synthesized:
            base = origin.authored_name
            display = f"{base}@{origin.index}" if counts[base] > 1 else base
            renames[b.meta.step_id] = display
    return renames


def _rewrite_step_source(raw: Any, renames: dict[str, str]) -> Any:
    if isinstance(raw, str) and "/" in raw:
        step_id, port = raw.split("/", 1)
        if step_id in renames:
            return f"{renames[step_id]}/{port}"
    elif isinstance(raw, list):
        return [_rewrite_step_source(it, renames) for it in raw]
    elif isinstance(raw, dict):
        return {k: _rewrite_step_source(v, renames) for k, v in raw.items()}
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

    if workflow_temp.get("class") == "CommandLineTool":
        step_id = str(workflow_temp.get("id") or wkflw_name)
        workflow_temp = {"steps": [{"id": step_id, "run": workflow_temp}]}

    project_config = sophios_config.load_config()
    search_dirs, namespace_dirs = _config_search_dirs(project_config)
    policy = legacy.InferencePolicy(
        renaming_conventions=tuple(sophios_config.renamings_of(project_config)),
    )

    wic_text = yaml.dump(_desugared_to_tagged(workflow_temp), Dumper=_WicTagDumper, sort_keys=False)
    resolver = driver.CompositeResolver(
        base_dir=Path.cwd(),
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        legacy_policy=policy,
    )
    obj, stage12_diags = resolver.resolve_wic_text(wic_text, f"{wkflw_name}.wic")
    if obj is None or any(d.severity is diagnostics.Severity.ERROR for d in stage12_diags) or not isinstance(obj, abt.Workflow):
        raise diagnostics.SophiosError(stage12_diags)

    if resolver.declarations:
        steps_s = ", ".join(d.step_id for d in resolver.declarations)
        print(
            f"Real-time analysis runs only with --run_local; the returned workflow has no step for {steps_s}",
            file=sys.stderr,
        )

    lowered = lower_for_runtime(obj, target="cwl")
    cwl_tree_run, _ = inline_cwl_artifact(lowered.artifact)
    yaml_inputs = runner_job_inputs(lowered.bound_inputs, lowered.output_targets)
    _apply_step_renames(cwl_tree_run, _authored_step_renames(obj))

    compute_workflow: Json = {
        "name": wkflw_name,
        "cwlJobInputs": yaml_inputs,
        **cwl_tree_run,
        "retval": "0",
    }
    return compute_workflow


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=3000)
