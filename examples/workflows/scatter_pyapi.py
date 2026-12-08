from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Map one step over the Cartesian product of two array-valued inputs."""
    array_ind = Step(
        Tool.load(ADAPTERS / "array_indices.cwl")(
            input_array=["hello world", "not", "what world?"],
            input_indices=[0, 2],
        ),
        name="array_ind",
    )
    selected = types.unbox(array_ind.outputs.output_array, types.List(types.String()), name="selected")
    pairs = types.product(selected.output, selected.output, name="pairs")
    echo_3 = Tool.load(ADAPTERS / "echo_3.cwl")
    echo_map = Step.map(
        pairs.output,
        lambda pair: Step(echo_3(message1=pair._0, message2=pair._1, message3="scalar"), name="echo_3"),
        name="echo_map",
    )
    return Workflow(
        "scatter_pyapi_py",
        steps=[array_ind, selected, pairs, echo_map],
        outputs=types.Outputs(printed=echo_map.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
