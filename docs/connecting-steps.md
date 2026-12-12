# Connecting steps

After this page you will be able to pass one step's output to another,
give the workflow's result a name of your own, and let one result feed two
steps that a third step joins. You will also know the rules a connection
follows and the code Sophios gives for each broken one.

## Pass an output to a later step

You have connected steps since [Your first workflow](first-workflow.md):

```{literalinclude} cookbook/greeting.wic
:language: yaml
:caption: greeting.wic
```

In `.wic`, `!&` on an entry of a step's `out:` gives that
[output](words.md#output) a name, and `!*` on a later step's input uses it:
`file: !& empty_file` on `touch`, `file: !* empty_file` on `append`. Each
such use is a **connection**.

In Python the output itself is the name: `.bind(file=touch.outputs.file)`
connects `touch`'s output `file` to `append`'s input `file`.

### The rules a connection follows

- A name is given before it is used. In `.wic`, a step reads only names
  given by steps above it. In Python, the step that makes an output comes
  before the step that reads it in the list of steps.
- A name is given once in a workflow.
- `!&` goes only on an entry of `out:`, because a connection starts where
  its value is made.
- Any number of later steps may use a name. A name nothing uses is not an
  error.
- The output's type must fit the input's: a `String` never goes into a
  `File` ([Types and records](types-and-records.md)).
- In Python, a `File` input takes an output or a `Path`. A string is never a
  connection.

## Name the workflow's result

A **workflow output** is a result the workflow gives back, under a name you
choose. Whoever runs the workflow, or a workflow that uses it as a step,
finds the greeting file by that name, without knowing which step made it.
Save this pair:

```{literalinclude} cookbook/greeting_output.wic
:language: yaml
:caption: greeting_output.wic
```

```{literalinclude} cookbook/greeting_output.py
:language: python
:caption: greeting_output.py
```

In `.wic`, `outputs:` names `greeting`, and `!* greeting_file` says it is
the file `append` made. In Python,
`outputs=types.Outputs(greeting=append.outputs.file)` says the same in one
line. Run either form:

```bash
sophios --yaml greeting_output.wic --run_local
```

```bash
python greeting_output.py
```

`output_greeting_output.json` lists the result under your name, `greeting`.
The name stays the same when you add or move steps.

A workflow gives back only the outputs it names. You can check that from
Python, after `greeting_output.py` is saved:

```python
import yaml

from greeting_output import workflow

artifact = workflow().compile().artifact
print(sorted(yaml.safe_load(artifact.files[artifact.root_file])['outputs']))
```

```text
['greeting']
```

A Python workflow that names no outputs works them out: every output that
no step of the workflow reads. A `.wic` file always lists its outputs under
`outputs:`.

A workflow output names exactly one step output. To give back several files
as one, pass them to one step's input as a list, as
[Types and records](types-and-records.md) shows, and name that step's
output.

## Branch and join

So far each result has fed exactly one later step, so the workflow has been
a straight line. Real analyses branch: one result feeds several steps that
do not depend on each other, and a later step joins what they made.

Here the greeting file feeds two steps. `shout` writes a copy in capital
letters, and `word_count` counts its words. Then `combine` puts both into
one report. The three tools are small CWL files kept beside the workflow:

```{literalinclude} cookbook/shout.cwl
:language: yaml
:caption: shout.cwl
```

```{literalinclude} cookbook/word_count.cwl
:language: yaml
:caption: word_count.cwl
```

```{literalinclude} cookbook/combine.cwl
:language: yaml
:caption: combine.cwl
```

Save the workflow in either form:

```{literalinclude} cookbook/greeting_graph.wic
:language: yaml
:caption: greeting_graph.wic
```

```{literalinclude} cookbook/greeting_graph.py
:language: python
:caption: greeting_graph.py
```

`greeting_file` is used twice, by `shout` and by `word_count`: that is the
branch. `combine` reads `shouted_file` and `counts_file`, one from each
branch: that is the join. In Python, `append.outputs.file` is bound to two
steps, and `combine` takes one input from each. `run: shout.cwl` finds the
file beside the workflow; `Path(__file__).with_name('shout.cwl')` is the
same file beside the script. [Steps and tools](steps-and-tools.md) explains
how a step names its tool.

To see the graph, add `--graphviz` to a compile, or call
`workflow().draw()` in Python:

```bash
sophios --yaml greeting_graph.wic --generate_cwl_workflow --graphviz
```

![The greeting graph: append feeds shout and word_count, which both feed combine](cookbook/greeting_graph.wic.gv.png)

Each arrow is a connection you wrote. [Drawing a workflow](drawing.md)
explains the rest of the picture. Run either form:

```bash
sophios --yaml greeting_graph.wic --run_local
```

```bash
python greeting_graph.py
```

`report.txt` in the output folder holds both results:

```text
HELLO, SOPHIOS
2 /var/lib/cwl/stg757b1674-b08a-4f51-91c7-3ad8eb0f0c54/greeting.txt
```

### The order comes from the connections

The runner's log shows the order in which it started the steps:

```text
INFO [workflow ] starting step touch
INFO [workflow ] starting step append
INFO [workflow ] starting step shout
INFO [workflow ] starting step word_count
INFO [workflow ] starting step combine
```

Run it again, and `shout` and `word_count` may swap. The runner starts a
step once every value it reads exists. Both waited only for `append`, so
either could go first, and `combine` waited for both. The order of your
list of steps does not decide when a step runs; it decides only which steps
a step may read from. [How the pieces fit](words.md#how-the-pieces-fit)
explains the graph.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `E201`, Unbound `!* greeting_fil` | used a name no step above gave | correct the name, or move the step that gives it above |
| `E201`, Unbound `!* _out_touch_file`, in Python | listed a step before the step whose output it reads | list the steps in the order they read from each other |
| `E202`, Duplicate binder `made` | gave one name to two outputs | give each output its own name |
| `E203` at a `!*` | connected an output of one type to an input of another | connect an output of the input's type |

## Next

In [Steps and tools](steps-and-tools.md) you will see how a step names the
tool it runs, and use one tool twice.
