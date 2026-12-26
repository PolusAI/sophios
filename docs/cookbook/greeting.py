"""Create a file, write a greeting into it, and read it back."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """The same three steps as greeting.wic."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.file, str='Hello, Sophios')
    )
    cat = Step('cat', Tool.load('std/cat')).bind(file=append.file)
    outputs = Outputs(greeting=append.file, message=cat.stdout)
    return Workflow('greeting', steps=[touch, append, cat], outputs=outputs)


if __name__ == '__main__':
    workflow().run()
