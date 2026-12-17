from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Build the smallest useful Sophios workflow."""
    echo = Step("echo", Tool.load("std/echo")).bind(message="hello world")
    return Workflow(
        "helloworld_pyapi_py",
        steps=[echo],
        outputs=Outputs(stdout=echo.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
