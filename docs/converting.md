# Converting between `.wic` and Python

After this page you will be able to write a Python workflow out as a `.wic`
file, read a `.wic` file into Python, and turn a CWL tool or a Nextflow
process into a `.wic` tool you can read and change.

You will want this to hand a Python workflow to a colleague who works in
files, to bring a shared `.wic` workflow into a Python program, or to see
what a tool written by someone else does, in the words these pages use.

## Python to `.wic`

Run this beside `greeting.py` from [Your first workflow](first-workflow.md):

```python
from pathlib import Path

from greeting import workflow

Path('greeting_out.wic').write_text(workflow().write_wic(), encoding='utf-8')
```

`write_wic()` gives the workflow as `.wic` text. For `greeting.py` the file
reads:

```yaml
workflow: greeting
steps:
  touch:
    run: /home/you/sophios/cwl_adapters/touch.cwl
    in:
      filename: greeting.txt
    out:
      file: !& _out_touch_file
  append:
    run: /home/you/sophios/cwl_adapters/append.cwl
    in:
      file: !* _out_touch_file
      str: Hello, Sophios
    out:
      file: !& _out_append_file
  cat:
    run: /home/you/sophios/cwl_adapters/cat.cwl
    in:
      file: !* _out_append_file
    out:
      output: !& _out_cat_output
outputs:
  greeting: !* _out_append_file
  message: !* _out_cat_output
```

It is `greeting.wic` with two differences:

- Each step names its tool by the path it was loaded from, so the file needs
  no search path.
- A connection made in Python has no name, so each `!&` name is made from
  the step and its output: `_out_touch_file` is `touch`'s `file`.

A tool built in Python is written in full under `run:`. Inputs and outputs
that the workflow worked out for itself are written out, so a `.wic` file
always lists them. Run the file as any `.wic` file:

```bash
sophios --yaml greeting_out.wic --run_local
```

## `.wic` to Python

```python
from pathlib import Path

from sophios.api.python import Workflow

greeting = Workflow.from_wic('greeting.wic', search_dirs=[Path('../../cwl_adapters')])
compiled = greeting.compile()
```

`Workflow.from_wic()` reads a current `.wic` workflow, from a path or from
its text, and finds the tools its steps name beside the file and in
`search_dirs`. The result runs, draws and compiles like a workflow built in
Python, and a `Step` can run it. A file with a mistake raises one
`SophiosError`, which holds the same messages the command line prints.
`Tool.from_wic()` reads a `.wic` tool the same way.

`Workflow.load()` and `Tool.load()` read any file Sophios reads: a `.wic`
file in either format, a CWL file, or a Nextflow file.

## Bring in a CWL tool or a Nextflow process

`sophios import` turns a CWL file, a Nextflow process or an old `.wic` file
into a current `.wic` file. Here is `word_count.cwl` from
[Steps and tools](steps-and-tools.md):

```bash
sophios import word_count.cwl -o word_count.wic
```

```yaml
tool: word_count
container: debian:bookworm-slim
inputs:
  text: File
outputs:
  counts: File = glob("counts.txt")
stdout: counts.txt
command: wc -w {text}
```

Without `-o`, the file is printed instead. A Nextflow process is named by
its file and the process's name, `sophios import align.nf#ALIGN`. In
Python, `write_wic(convert=True)` does the same for each tool or workflow a
`Workflow` loaded from a file.

Whatever workflow Sophios reads (a `.wic` file in either format, a CWL
file, a Nextflow process), it writes as a current `.wic` file that reads
back to the same workflow, or refuses with `E301` and names the part the
current format cannot say. Sophios's own
tests check this on every old `.wic` file, CWL file and Nextflow file in its
tests and tutorials.

### When a tool cannot be written as `.wic`

Some tools say things the `.wic` language has no words for. A CWL tool that
builds its command with JavaScript expressions, such as `append.cwl` in the
repository, is one:

```text
error [E301] Opaque 'cwl' task 'append' cannot be lifted losslessly to 0.2.0 `.wic` Fix: Pass `--scaffold` (or `scaffold=True`) to emit an editable 0.2.0 tool stub.
```

Such a tool still runs: a workflow can name it under `run:` as it is, on the
CWL target ([Words used in these pages](words.md#target)). To have a `.wic`
tool you can change, add `--scaffold` (in Python, `write_wic(scaffold=True)`):
Sophios writes the tool with its inputs and outputs and a `script:` to fill
in yourself.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `error [E301]` naming a tool | imported a tool `.wic` has no words for | keep using the tool as it is, or add `--scaffold` and fill in the script |
| `[E301]` from `write_wic()` | wrote a workflow that only loaded a file | write it with `write_wic(convert=True)` |

## Next

The next part of the guide is about tools. In
[Writing tools in Python](tool-builder.md) you will write the word counter
from [Steps and tools](steps-and-tools.md) without writing any CWL.
