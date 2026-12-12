from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Create a file, append Hello and World!, and read it back."""
    touch = Step("touch", Tool.load(ADAPTERS / "touch.cwl")).bind(filename="empty.txt")
    append_tool = Tool.load(ADAPTERS / "append.cwl")
    hello = Step("append_hello", append_tool).bind(file=touch.outputs.file, str="Hello")
    world = Step("append_world", append_tool).bind(file=hello.outputs.file, str="World!")
    cat = Step("cat", Tool.load(ADAPTERS / "cat.cwl")).bind(file=world.outputs.file)
    return Workflow(
        "multistep1_pyapi_py",
        steps=[touch, hello, world, cat],
        outputs=types.Outputs(result=cat.outputs.output),
    )


if __name__ == "__main__":
    workflow().run()
