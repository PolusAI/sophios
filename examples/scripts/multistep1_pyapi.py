from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Create a file, append Hello and World!, and read it back."""
    touch = Step(Tool.load(ADAPTERS / "touch.cwl")(filename="empty.txt"), name="touch")
    append_tool = Tool.load(ADAPTERS / "append.cwl")
    hello = Step(append_tool(file=touch.outputs.file, str="Hello"), name="append_hello")
    world = Step(append_tool(file=hello.outputs.file, str="World!"), name="append_world")
    cat = Step(Tool.load(ADAPTERS / "cat.cwl")(file=world.outputs.file), name="cat")
    return Workflow(
        "multistep1_pyapi_py",
        steps=[touch, hello, world, cat],
        outputs=types.Outputs(result=cat.outputs.output),
    )


if __name__ == "__main__":
    workflow().run()
