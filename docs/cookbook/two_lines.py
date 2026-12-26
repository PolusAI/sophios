"""One tool used twice: two appends, each a step under its own name."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Write two lines into greeting.txt with std/append steps."""
    append_tool = Tool.load('std/append')
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    hello = (
        Step('hello', append_tool)
        .bind(file=touch.file, str='Hello, Sophios')
    )
    goodbye = (
        Step('goodbye', append_tool)
        .bind(file=hello.file, str='Goodbye for now')
    )
    cat = Step('cat', Tool.load('std/cat')).bind(file=goodbye.file)
    return Workflow(
        'two_lines',
        steps=[touch, hello, goodbye, cat],
        outputs=Outputs(message=cat.stdout),
    )


if __name__ == '__main__':
    workflow().run()
