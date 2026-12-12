# Inputs and values

After this page you will be able to leave a value open in a workflow and
give it when you run, point a step at a file you already have, and write a
file or a folder into the workflow itself. You will also know where Sophios
reads a relative path from, and what it says when a value does not fit.

This page builds on [Your first workflow](first-workflow.md) and works in
the same `sophios-tutorial/` folder.

## Make the greeting a workflow input

The greeting workflow writes `Hello, Sophios` every time it runs. A real
analysis is the other way round: the steps stay the same and the data
changes. A **workflow input** is a value the workflow leaves open, to be
given when it runs ([input](words.md#input)).

Save this as `greeting_input.wic`:

```{literalinclude} cookbook/greeting_input.wic
:language: yaml
:caption: greeting_input.wic
```

and this as `greeting_input.py`:

```{literalinclude} cookbook/greeting_input.py
:language: python
:caption: greeting_input.py
```

Two things changed from `greeting.wic`:

- `inputs:` declares a workflow input, `message`, of type `String`. In
  Python, `types.Inputs(message=types.String)` declares it, and
  `inp.message` is the handle you use for it.
- `append`'s `str` reads it: `str: !* message` in `.wic`,
  `.bind(str=inp.message)` in Python. A workflow input is a name every step
  of the workflow can read, as it reads a step's output.

In Python you may leave out `inputs=`. The workflow then works its inputs
out: every declared input its steps read, and every input a step needs but
was not given, under that input's own name.

## Give it a value when you run it

The value comes from an **inputs file**: a YAML file with one line per
workflow input. Save this as `job.yml`:

```yaml
message: Hello from the inputs file
```

Then run either form:

```bash
sophios --yaml greeting_input.wic --inputs_file job.yml --run_local
```

```bash
python greeting_input.py
```

The Python script names the same file in its last line,
`run(inputs_file='job.yml')`. `run(inputs={'message': 'Hello'})` gives the
values as a Python dict instead.

`greeting.txt` in the output folder now holds `Hello from the inputs file`,
and `output_greeting_input.json` holds the workflow's output:

```text
    "printed": "Hello from the inputs file\n",
```

Change the line in `job.yml` and run again: the workflow is the same, and
the greeting is new.

## Read a file you already have

A value can be a file. Make one to read:

```bash
echo "A line I wrote myself" > data.txt
```

and save this pair, which reads it back with `cat`:

```{literalinclude} cookbook/cat_file.wic
:language: yaml
:caption: cat_file.wic
```

```{literalinclude} cookbook/cat_file.py
:language: python
:caption: cat_file.py
```

`data` is a workflow input of type `File`. Save its value in `data_job.yml`:

```yaml
data: data.txt
```

The Python script gives the same value in its last line,
`run(inputs={'data': 'data.txt'})`. Run either form:

```bash
sophios --yaml cat_file.wic --inputs_file data_job.yml --run_local
```

```bash
python cat_file.py
```

`output_cat_file.json` holds the line you wrote:

```text
{
    "contents": "A line I wrote myself\n"
}
```

## Write a file into the workflow

When a step always reads the same file, write its path into the workflow,
as a [value written in place](words.md#value-written-in-place). The workflow
then needs no inputs file:

```yaml
workflow: cat_in_place
steps:
  cat:
    run: cat.cwl
    in:
      file: data.txt
    out:
      output: !& contents
outputs:
  contents: !* contents
```

```python
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=Path('data.txt'))
cat_in_place = Workflow('cat_in_place', steps=[cat], outputs=types.Outputs(contents=cat.outputs.output))
```

In `.wic`, a path on a `File` or `Dir` input is that file or folder. In
Python the path is a `Path`; a plain string is refused on a `File` input,
so a file is never mistaken for text. `write_wic()` writes the path with
`!ii` in front, `file: !ii data.txt`, which means the same thing and says
plainly that the value is written in place.

A folder works the same way. A folder written in place on an input that a
tool writes into, such as `outDir: results`, is the name of the folder the
tool makes. It stays that name in the workflow, wherever it runs; on
cwltool and Toil, Sophios also names it in the job, because those runners
make an output folder only when the job names it.

## Where a relative path points

`data.txt` is a relative path, and each form reads it from where it was
written:

- a path in a `.wic` file is read from the folder of that file;
- a path in an inputs file is read from the folder of the inputs file;
- a `Path` in Python is read from the current folder, as Python reads any
  path, or, when the run is given `config=RunConfig(folder).relative_to(path)`,
  from that `path` ([Running workflows](running.md)).

So `sophios --yaml sophios-tutorial/cat_file.wic --inputs_file
sophios-tutorial/data_job.yml --run_local` finds `sophios-tutorial/data.txt`
wherever you run it from. Before a run, Sophios turns each such path into a
full path, so the runner reads the file you meant; the file itself stays
where it is.

A folder that a tool writes into is the exception: it is not read from
anywhere. `outDir: results` names the folder the tool makes, and the name
stays as you wrote it.

The runner gives a tool its input files read-only. A tool that writes into
an input file needs a writable copy in its working folder;
[The CWL you still need](cwl-you-still-need.md) explains how.

## The type of a value

Every value must have the type of the input it is given to. In a `.wic` file,
YAML decides the type of what you write: `7` is a number and `'7'` is text.
In Python, the type of the Python value is the type Sophios sees.

Sophios converts a value only where nothing is lost: a value into an
optional input of its type, and a name into an Enum that declares it. An
`Int` is not a `Float`, and an Enum is not a `String`.

An input of a union type, such as `String | File`, takes a value of any of
its types. `{File: data.txt}` names the type. A value written plainly is a
file or folder only when no other type takes it. When two types still take
it, the value is an `E203` error, and you name the type:

```yaml
in:
  label: hello            # String | File: the String hello
  source: {File: data.txt} # String | File: the file data.txt
  mode: {String: fast}     # String | Enum(fast, careful): without the name, E203
```

In Python, a `Path` is a file or folder and a `str` is text.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `error [E203] Literal does not match StringT()` | wrote a value of the wrong type, such as `filename: 7` | write a value of the input's type: `filename: '7'` |
| `[E203] Expected String, got int` in Python | bound a value of the wrong type | bind a value of the input's type |
| `[E203] File ports take a Path or a port handle, not str` | bound a string to a `File` input in Python | write `Path('data.txt')` |
| `error [E203] Unknown input 'file_name'` | named an input the tool does not have | use a name the message lists after `Allowed:` |
| `Missing required input parameter 'message'` from the runner | ran without a value for a workflow input | give it in the inputs file, or with `inputs=` in Python |

The last one comes from the runner, when the run starts and before any step
runs. Sophios does not ask for every workflow input when it compiles,
because the value may come from an inputs file or from a workflow that uses
this one as a step.

In Python, giving an input a value again replaces the earlier value: the
last one wins.

## Next

So far each step hands its result to the next one. In
[Connecting steps](connecting-steps.md) you will learn the rules for those
connections, name the workflow's result yourself, and let the greeting
branch into two steps.
