"""Canonical end-to-end example: CommandLineTool -> Tool.from_clt -> Workflow -> compute service."""
import json
import sys

from sophios.api.python import Step, Tool, Workflow, types
from sophios.api.python.legacy import CommandLineTool, Input, Inputs, Output, Outputs, cwl
from sophios.compute import RunConfig, Service, SlurmSettings, build_request
from sophios.runtime.status import RunState

SERVICE_URL: str | None = None
BASEPATH = '/projects/collabs/mock_common'


def build_autoseg_CLT() -> CommandLineTool:
    """Create the SAM2.1 autosegmentation CLT using the legacy CLT builder."""
    inputs = Inputs(
        input=Input(cwl.directory, flag="--inpDir", position=1)
        .label("Input OME-Zarr")
        .doc("The OME-Zarr volume: its root, which holds .zattrs"),
        output=Input(cwl.directory, flag="--outDir", position=2)
        .label("Output segmentation OME-Zarr")
        .doc("An empty folder; filled with a copy of the input whose level 0 holds the labels"),
        model=Input(cwl.directory)
        .label("Models folder")
        .doc("Staged as ./models, from which the plugin loads sam2.1_hiera_small.pt"),
    )
    outputs = Outputs(
        output=Output(cwl.directory, glob="$(inputs.output.basename)").label("Output segmentation OME-Zarr")
    )
    return (
        CommandLineTool("ichnaea_segmentation", inputs, outputs)
        .describe(
            "ichnaea segmentation",
            "SAM2.1 autosegmentation of an OME-Zarr volume, one Z slice at a time.\n",
        )
        .edam()
        .gpu(cuda_version_min="12.6", compute_capability="3.0", device_count_min=1)
        .docker("vjaganat90/ichnaea-segmentation-plugin:devn")
        .stage(inputs.output, writable=True)
        .stage(inputs.model, entryname="models")
        .resources(cores=4, ram=64000)
    )


def workflow(workflow_name: str = "autoseg_workflow") -> Workflow:
    """Build the 0.2.0 autosegmentation `Workflow`."""
    autoseg_tool = Tool.from_clt(build_autoseg_CLT())
    wf_in = types.Inputs(
        autoseg_input=types.Dir(),
        autoseg_output=types.Dir(),
        autoseg_model=types.Dir(),
    )
    autoseg = Step(
        autoseg_tool(
            input=wf_in.autoseg_input,
            output=wf_in.autoseg_output,
            model=wf_in.autoseg_model,
        ),
        name="autoseg",
    )
    return Workflow(
        workflow_name,
        inputs=wf_in,
        steps=[autoseg],
        outputs=types.Outputs(autoseg_output=autoseg.outputs.output),
    )


def main() -> int:
    """Build the workflow and its request; run it on the compute service when `SERVICE_URL` is set."""
    job_inputs = {
        'autoseg_input': 'input_directory',
        'autoseg_output': 'segmentation_compact',
        'autoseg_model': 'model_directory',
    }
    autoseg_workflow = workflow("autoseg_workflow")
    config = RunConfig('results_compact').relative_to(BASEPATH).slurm_settings(
        SlurmSettings(steps_partition='normal', gpu_partition='normal_gpu')
    )

    if SERVICE_URL is None:
        request = build_request(autoseg_workflow, config, inputs=job_inputs)
        print(json.dumps(request, indent=4))
        print("Set SERVICE_URL to run it.")
        return 0

    run = Service(SERVICE_URL).submit(autoseg_workflow, config, inputs=job_inputs)
    if run.wait().state is not RunState.COMPLETED:
        print(run.logs(), file=sys.stderr)
        return 1
    print(f'{run.id} COMPLETED: {run.outputs()}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
