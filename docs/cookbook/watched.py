"""Watch a running workflow by running `cat` beside it on `greeting.txt` via `RunConfig.watch`."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow
from sophios.runners import RunConfig, Watch

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Create and append `greeting.txt`; pair with `RunConfig().watch(...)` to observe live."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    return Workflow('watched', steps=[touch, append], outputs=Outputs(greeting=append.outputs.file))


if __name__ == '__main__':
    observer = Tool.load(ADAPTERS / 'cat.cwl')
    config = RunConfig().watch(Watch(observer, live={'file': 'greeting.txt'}, max_runs=3))
    workflow().run(config=config)
