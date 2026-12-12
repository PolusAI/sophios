# Subworkflows

After this page you will be able to take part of a workflow, make it a
workflow of its own, and run it as one step of a larger workflow. A
workflow used as a step is a **subworkflow**.

As an analysis grows, parts of it get names of their own: "prepare the
sample", "fit the model". A subworkflow gives such a part one name, one
file and one set of inputs and outputs, so you can use it in many
workflows.

## A workflow as a step

The part of the greeting that makes the greeting file, `touch` and
`append`, becomes `make_greeting.wic`. It names its result `greeting`, as
in [Connecting steps](connecting-steps.md#name-the-workflows-result):

```{literalinclude} cookbook/make_greeting.wic
:language: yaml
:caption: make_greeting.wic
```

The workflow that uses it, `nested.wic`, has two steps. The first runs
`make_greeting`, and the second reads the greeting it made:

```{literalinclude} cookbook/nested.wic
:language: yaml
:caption: nested.wic
```

In Python, the subworkflow is a `Workflow`, built by a function, and
`Step('make_greeting', make_greeting())` runs it as a step:

```{literalinclude} cookbook/nested.py
:language: python
:caption: nested.py
```

`run: make_greeting` names the file `make_greeting.wic`, found beside
`nested.wic` ([Steps and tools](steps-and-tools.md#name-the-tool-a-step-runs)).
Run either form:

```bash
sophios --yaml nested.wic --run_local
```

```bash
python nested.py
```

`cat` reads back `Hello`, the greeting the subworkflow made, and
`output_nested.json` lists the workflow's own output, `message`.

## What a subworkflow takes and gives back

A subworkflow is used the way a tool is:

- Its `outputs:` are all the larger workflow sees of it. The calling step
  reads them as it reads any step's outputs: `greeting: !& made` under
  `out:` in `.wic`, `made.outputs.greeting` in Python.
- Its `inputs:` are the inputs of the calling step. Give them values under
  the calling step's `in:`, or with `.bind(...)` in Python.

For example, if `make_greeting.wic` declared `inputs: {line: String}` and
its `append` read `str: !* line`, the calling step would say (an excerpt):

```yaml
  make_greeting:
    run: make_greeting
    in:
      line: Hello from the larger workflow
    out:
      greeting: !& made
```

A step inside the subworkflow reads only the subworkflow's own inputs and
steps, never a step of the larger workflow. Everything it needs comes
through its inputs.

A calling step takes every key any step takes. `each:` runs the whole
subworkflow once per item, and `when:` decides whether it runs at all.

[Drawing a workflow](drawing.md) draws each subworkflow as a box around its
steps, a quick way to check what crosses into it and out of it.

## When to make one

Make a subworkflow when part of a workflow has a name of its own and is
worth using again: the same preparation in front of several analyses, or a
part a colleague looks after. It costs one more file and a set of inputs
and outputs to keep in step. A single tool needs no subworkflow, since a
tool can already be used in many steps, and a part used in one place reads
more easily where it is.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `error [E104] Missing target 'make_greeting'` | named a subworkflow Sophios cannot find | keep the file beside the workflow, or add its folder to `[search_paths_wic]` in `sophios.toml` |
| `error [E203] Unknown input` on the calling step | gave a value to an input the subworkflow does not declare | declare it under the subworkflow's `inputs:` |
| `error [E204] Missing input` on the calling step | left out an input the subworkflow needs | give it a value under the calling step's `in:` |
| `error [E207]` | an old-format file calls a current one | turn the old file into the current language ([Moving from the old format](old-format.md)) |

## Next

You have written every workflow twice. In
[Converting between `.wic` and Python](converting.md) you will let Sophios
turn one form into the other, and bring in a CWL or Nextflow file.
