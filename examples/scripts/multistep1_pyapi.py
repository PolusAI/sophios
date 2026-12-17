from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Create a file, append Hello and World!, and read it back."""
    touch = Step("touch", Tool.load("std/touch")).bind(filename="empty.txt")
    append_tool = Tool.load("std/append")
    hello = (
        Step("append_hello", append_tool)
        .bind(file=touch.outputs.file, str="Hello")
    )
    world = (
        Step("append_world", append_tool)
        .bind(file=hello.outputs.file, str="World!")
    )
    cat = Step("cat", Tool.load("std/cat")).bind(file=world.outputs.file)
    return Workflow(
        "multistep1_pyapi_py",
        steps=[touch, hello, world, cat],
        outputs=Outputs(result=cat.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
