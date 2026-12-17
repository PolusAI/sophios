"""Canonical end-to-end example: Tool -> Workflow -> compute service."""
import json
import sys

from sophios.api.python import (
    Inputs,
    Needs,
    Outputs,
    Stage,
    Step,
    Tool,
    Workflow,
    glob,
)
from sophios.api.python.types import Dir
from sophios.compute import RunConfig, Service, SlurmSettings, build_request
from sophios.runtime.status import RunState

SERVICE_URL: str | None = None
BASEPATH = '/projects/collabs/mock_common'


def build_autoseg_tool() -> Tool:
    """Create the SAM2.1 autosegmentation Tool."""
    inputs = Inputs(input=Dir, output=Dir, model=Dir)
    outputs = Outputs(output=glob(inputs.output.basename, Dir))
    return Tool(
        "ichnaea_segmentation",
        inputs=inputs,
        outputs=outputs,
        container="vjaganat90/ichnaea-segmentation-plugin:devn",
        command=["--inpDir", inputs.input, "--outDir", inputs.output],
        stage=[
            Stage(inputs.output, "{output.basename}", writable=True),
            Stage(inputs.model, "models"),
        ],
        needs=Needs(
            cores=4,
            memory="64000 MiB",
            gpus=1,
            gpu_runtime="12.6",
            gpu_capability="3.0",
        ),
    )


def workflow(workflow_name: str = "autoseg_workflow") -> Workflow:
    """Build the 0.2.0 autosegmentation `Workflow`."""
    autoseg_tool = build_autoseg_tool()
    wf_in = Inputs(
        autoseg_input=Dir,
        autoseg_output=Dir,
        autoseg_model=Dir,
    )
    autoseg = Step("autoseg", autoseg_tool).bind(
        input=wf_in.autoseg_input,
        output=wf_in.autoseg_output,
        model=wf_in.autoseg_model,
    )
    return Workflow(
        workflow_name,
        inputs=wf_in,
        steps=[autoseg],
        outputs=Outputs(autoseg_output=autoseg.outputs.output),
    )


def main() -> int:
    """Build the workflow request; submit when `SERVICE_URL` is set."""
    job_inputs = Inputs.of(
        autoseg_input='input_directory',
        autoseg_output='segmentation_compact',
        autoseg_model='model_directory',
    )
    autoseg_workflow = workflow("autoseg_workflow")
    config = RunConfig('results_compact').relative_to(BASEPATH).slurm_settings(
        SlurmSettings(steps_partition='normal', gpu_partition='normal_gpu')
    )

    if SERVICE_URL is None:
        request = build_request(autoseg_workflow, config, inputs=job_inputs)
        print(json.dumps(request, indent=4))
        print("Set SERVICE_URL to run it.")
        return 0

    run = Service(SERVICE_URL).submit(
        autoseg_workflow, config, inputs=job_inputs
    )
    if run.wait().state is not RunState.COMPLETED:
        print(run.logs(), file=sys.stderr)
        return 1
    print(f'{run.id} COMPLETED: {run.outputs()}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
