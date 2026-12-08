# Sophios

[![doc-build-status](https://readthedocs.org/projects/sophios/badge/?version=latest)](https://sophios.readthedocs.io/en/latest/)

Sophios is a workflow compiler. You write a workflow in Python, or in `.wic`, a short YAML format. Sophios holds it in a workflow model of its own, checks all of it before anything runs, and compiles it for a backend. Today that backend is the [Common Workflow Language](https://www.commonwl.org) (CWL), so what it writes runs under any CWL runner, with or without Sophios installed: cwltool on your machine, or Toil, which sends the steps to a cloud or to Slurm, LSF and other cluster schedulers.

An analysis is rarely one program: you clean the raw data, fit a model and compute statistics on it side by side, and put both into a figure. Steps, and the data that flows between them, make a graph. Run by hand or from a shell script, that graph works on your machine today; Sophios makes it a workflow that runs the same way on next month's data, on a colleague's machine and on a cluster. You describe each step: which program it runs, what you give it and which earlier results it reads. Sophios fills in the connections you leave out and tells you what it chose, stops on a value of the wrong type, a missing input file or a container engine that is not running, and runs every program in the container it asks for.

Sophios's Python API lives under `sophios.api.python`: `Workflow`, `Step` and `Tool` compose workflows and declarative tools, `sophios.api.python.types` defines port types, schemas, labels and combinators, and `sophios.api.python.legacy` holds the quarantined CWL v1.2 `CommandLineTool` builder.

## Documentation

The documentation is on [Read the Docs](https://sophios.readthedocs.io/en/latest/). Start with [Install](docs/install.md), then [Your first workflow](docs/first-workflow.md). A workflow runs on this machine ([Running workflows](docs/running.md)), on another computer of your own or a Slurm cluster, as yourself, over ssh ([Sites](docs/sites.md)), or on a cluster's compute service ([The compute service](docs/compute.md)), each taking the same `RunConfig`.

## Install

1. Install [Docker](https://docs.docker.com/get-docker/) and start it. Sophios runs each tool in the container image it names.
2. Create a conda environment with the programs pip cannot install, Node.js (the newest 26.x) and Graphviz:

   ```bash
   conda create --name sophios --channel conda-forge python=3.12 nodejs=26 graphviz
   conda activate sophios
   ```

3. Install Sophios:

   ```bash
   python -m pip install sophios
   ```

4. Check that it works, with an example workflow from this repository, whose `sophios.toml` names the tools it runs:

   ```bash
   git clone https://github.com/PolusAI/sophios.git
   mkdir sophios-check && cd sophios-check
   sophios --yaml ../sophios/docs/tutorials/multistep1.wic --run_local --quiet
   ```

   The last line starts with `Success! Runner outputs are under`.

The [install guide](docs/install.md) explains each step and what to do when one fails. To work on Sophios itself, start with the [developer guide](docs/dev/devguide.md).

## A first workflow

This workflow makes an empty file, writes a greeting into it, and reads the file back. Both forms are in `docs/cookbook/` of this repository:

```yaml
# greeting.wic
workflow: greeting
steps:
  touch:
    run: touch.cwl
    in:
      filename: greeting.txt
    out:
      file: !& empty_file
  append:
    run: append.cwl
    in:
      file: !* empty_file
      str: Hello, Sophios
    out:
      file: !& greeting_file
  cat:
    run: cat.cwl
    in:
      file: !* greeting_file
    out:
      output: !& message
outputs:
  message: !* message
```

```python
# greeting.py
"""Create a file, write a greeting into it, and read it back."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """The same three steps as greeting.wic."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=append.outputs.file), name='cat')
    return Workflow('greeting', steps=[touch, append, cat], outputs=types.Outputs(message=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
```

`!&` names a step's output and `!*` feeds it into a later step's input or a workflow output. In Python, typed call bindings and `Step.outputs` handles do each, and `ADAPTERS` is the repository's directory of example tools, which the `.wic` finds through the repository's `sophios.toml`. From `docs/cookbook/`, run either form:

```bash
sophios --yaml greeting.wic --run_local
python greeting.py
```

Both compile to the same CWL, check the machine, fetch the container images and run. Sophios writes the compiled CWL, the job file and the results under `autogenerated/` in the directory you run from. `--basepath` (or `basepath=` in Python) lets you choose another directory for them, and `--outdir` one for only the files the run produces. Every problem Sophios finds carries a code, and `sophios --explain <code>` says what to change.

## Writing a tool

When a program has no CWL description yet, the tool builder writes one, and the tool goes straight into a workflow. Here `wc -w` counts the words of the greeting:

```python
# count_words.py
"""Build a tool in Python, then run it in a workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

wc_inputs = types.Inputs(text=types.File())
word_count = Tool(
    'word_count',
    inputs=wc_inputs,
    outputs=types.Outputs(counts=types.Output(types.File(), stdout=True)),
    container='debian:bookworm-slim',
    command=['wc', '-w', wc_inputs.text],
    stdout='counts.txt',
)


def workflow() -> Workflow:
    """Create a file, write a line into it, and count its words."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    count = Step(word_count(text=append.outputs.file), name='word_count')
    return Workflow('count_words', steps=[touch, append, count], outputs=types.Outputs(counts=count.outputs.counts))


if __name__ == '__main__':
    Path('word_count.wic').write_text(word_count.write_wic(), encoding='utf-8')
    workflow().run()
```

The run writes `word_count.wic`, a tool file any `.wic` workflow can use, and leaves `counts.txt` in the output directory. [Writing tools in Python](docs/tool-builder.md) takes `Tool` one part at a time.

## License

MIT; see [LICENSE](LICENSE).
