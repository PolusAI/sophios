"""Watch a running workflow with `cat` on `greeting.txt` via `RunConfig`."""
from sophios.api.python import Outputs, Step, Tool, Workflow
from sophios.runners import RunConfig, Watch


def workflow() -> Workflow:
    """Create and append `greeting.txt`; pair with `RunConfig().watch(...)`."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    return Workflow(
        'watched',
        steps=[touch, append],
        outputs=Outputs(greeting=append.outputs.file),
    )


if __name__ == '__main__':
    observer = Tool.load('std/cat')
    watch = Watch(observer, live={'file': 'greeting.txt'}, max_runs=3)
    config = RunConfig().watch(watch)
    workflow().run(config=config)
