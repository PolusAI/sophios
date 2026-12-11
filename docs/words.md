# Words used in these pages

This page defines the words every other page uses. Each word means one thing,
everywhere. When a page uses one of them, it links here.

After this page you will know what a tool, a step and a workflow are, how
values reach a step, the three ways a step can run more than once or not at
all, and where a workflow goes to run.

## One workflow, both forms

Here is a small quality-control workflow, written in `.wic` and in Python
with the same names. It trims the reads of each sample and then checks each
trimmed file, quickly or carefully, as the person running it chooses. Both
are excerpts: the three tools they run, `trim`, `quick` and `careful`, are
`.wic` files beside the workflow, and the Python form loads them first, with
`Tool.load`.

```yaml
workflow: qc
inputs:
  samples: 'List(Record(id: String, reads: File))'
  mode: Enum(Fast, Careful)
steps:
  clean:
    run: trim
    each:
      sample: !* samples
    when: sample.id != "blank"
    in:
      reads: !* sample.reads
      adapters: data/adapters.fa
      min_quality: 20
    out:
      trimmed: !& trimmed
  check:
    match:
      on: !* mode
      cases:
        Fast: {run: quick}
        Careful: {run: careful}
    each:
      reads: !* trimmed
      drop_nulls: true
    out:
      report: !& reports
outputs:
  reports: !* reports
```

```python
class Mode(Enum):
    Fast = symbol()
    Careful = symbol()


wf_in = Inputs(samples=List(Record(id=String, reads=File)), mode=Mode)
clean = (
    Step("clean", trim)
    .each(sample=wf_in.samples)
    .when(lambda s: s.id != "blank")
    .bind(reads=lambda s: s.reads, adapters=Path("data/adapters.fa"), min_quality=20)
)
check = Step.match("check", wf_in.mode, {Mode.Fast: quick, Mode.Careful: careful})
check = check.each(reads=clean.outputs.trimmed, drop_nulls=True)
qc = Workflow("qc", steps=[clean, check], outputs=Outputs(reports=check.outputs.report))
```

The sections below name each part of it.

## Tool

A **tool** describes one program: what it is called, the inputs it takes,
the outputs it gives back, and the container image it runs in. A tool does
nothing by itself; a step runs it. A tool can be a `.wic` file (`tool:`), a
CWL file (`.cwl`), a Nextflow process (`.nf#NAME`), or a `Tool` built in
Python. `trim` above is a tool. [Writing tools in Python](tool-builder.md)
shows how to write one.

## Step

A **step** runs one tool, or one whole workflow, under a name of its own.
You give a step its values and read its results. `clean` and `check` are
steps. Two steps may run the same tool under two names. In Python a step is
`Step("name", tool)`; `.bind`, `.each` and `.when` each return a new step,
so you can chain them in the order you read them.
[Steps and tools](steps-and-tools.md) explains how a step names its tool.

## Workflow

A **workflow** is steps put together, with the inputs it takes and the
outputs it gives back. `qc` is a workflow. A workflow can be a step of
another workflow ([Subworkflows](subworkflows.md)).

In Python, `Workflow("name", steps=[...])` works out its own inputs and
outputs when you do not give them: its inputs are the declared inputs its
steps use, and every input a step needs but was not given; its outputs are
every output no step reads. `write_wic()` writes both out, so a `.wic` file
always lists them.

## Input

An **input** is a named value a tool or a workflow takes, with a type:
`reads` is a `File`, `min_quality` an `Int`. A step's inputs are its tool's.
Sophios checks every value against the type of the input it is given to
([Types and records](types-and-records.md)).

An input of a step gets its value in one of these ways:

- a value written in place (see below): `min_quality: 20`;
- an input of the workflow: `!* mode` in `.wic`, `wf_in.mode` in Python;
- an output of an earlier step: `!* trimmed`, `clean.outputs.trimmed`;
- one item of a list, when the step loops: `each:`, `.each(...)`;
- nothing, when the input has a default or is optional.

## Output

An **output** is a named value a tool or a workflow gives back: `trimmed`,
`report`. In `.wic`, `!&` gives a step's output a name and `!*` uses that
name later; in Python the output is `clean.outputs.trimmed`. Each use of an
output by a later step is a **connection**. Connections decide the order:
`check` reads `trimmed`, so it runs after `clean`
([Connecting steps](connecting-steps.md)).

## Value written in place

A **value written in place** is a value written into the workflow itself,
rather than given when it runs: `min_quality: 20`, or a path on a `File` or
`Dir` input, such as `adapters: data/adapters.fa`. In `.wic` a relative path
is read from the folder of the `.wic` file. In Python a path is a `Path`.
You may write `!ii` in front of a value to say plainly that it is one;
`write_wic()` writes a path that way.

A value lives in one place. A folder written in place on an input a tool
writes into, such as `outDir: results`, stays a folder in the workflow; only
a run on cwltool or Toil also puts it in the job, because those runners make
an output folder only when the job names it.

## Loop (`each`)

A **loop** runs a step once per item of a list. In `.wic` it is `each:`,
which reads like `in:`: the name on the left is one item of the list on the
right. `sample: !* samples` runs `clean` once per sample. In Python it is
`.each(sample=wf_in.samples)`.

- When the name is an input of the tool, the item goes into that input:
  `reads: !* trimmed` in `check`.
- Otherwise the name is a name for the item, used under `in:` or `when:`:
  `sample` above, whose fields are `sample.id` and `sample.reads`.
- Lists named side by side walk together, first with first.
- A second `each:` inside the first, or a second `.each(...)`, is a loop in
  a loop: every combination, grouped by the item of the outer loop.
- `drop_nulls: true` (`drop_nulls=True`) skips the items that are absent,
  such as the samples `clean` skipped.

The outputs of a step that loops are lists, one item per run.
[Loops, conditions and matches](scatter-and-conditions.md) teaches it.

## A function of the item

Any value a step takes can be a function of the item: a Python function that
Sophios calls once, when it builds the step, with a placeholder for the item.
What it returns becomes part of the `.wic`. In `clean`,
`reads=lambda s: s.reads` gives each run the reads of its sample, and Sophios
writes it as `reads: !* sample.reads`.

The function gets the items by position, in the order they were named, so
the name of its parameter does not matter. Do not reuse the name given to
`.each`: write `lambda s: s.reads`, not `lambda sample: sample.reads`, so the
two are not mistaken for one thing. The function may use other handles from
your code, such as a workflow input; those are references, not state.

The same works wherever a step has items: in `.bind`, `.each` and `.when`,
in the `key=` of `group_by` and the `on=` of `join`, and in `.opt` and
`.repeat` of a tool's command.

## Condition (`when`)

A **condition** decides whether a step runs. `when: sample.id != "blank"`
runs `clean` only for the samples whose id is not `blank`; in Python it is
`.when(lambda s: s.id != "blank")`. A condition can be a workflow input of
type `Bool`, a comparison, or `and`, `or` and `not` of them. A step that did
not run gives no value, so its outputs are optional.

## Match

A **match** runs one of several tools, chosen by a value. `check` runs
`quick` when `mode` is `Fast` and `careful` when it is `Careful`. A match is
keyed by the cases of the type it matches: an Enum's own members,
`Some` and `Null` for an optional value, `File` and `Dir` for
a value that is one or the other, and the cases of a declared `Sum`. A string
is never a key. A case may name a tool, give a plain value, or be `null` (in
Python, `None`) for "nothing runs". Values, loops and conditions written on
the step reach every case that has the input.

## Target

A **target** is the workflow language Sophios writes your workflow in so
that a runner can run it. There are two: CWL (the default) and Nextflow
(`--target nextflow`). Not every tool can be written for both. A CWL tool
that Sophios cannot read into its own form, such as the example
`append.cwl`, which builds its command with CWL expressions, runs only on the
CWL target; on Nextflow, Sophios says so (`E301`) before anything runs.
[Compiling to CWL](compiling-to-cwl.md) and [Nextflow](nextflow.md) show
what each target writes.

## Runner

A **runner** is the program that runs what Sophios wrote: it starts each
step once its inputs exist, in the container its tool names. On the CWL
target the runner is cwltool (the default, on one machine) or Toil (which
can also send steps to a cluster). On the Nextflow target it is Nextflow.
[Running workflows](running.md) shows how to choose one.

## How the pieces fit

A workflow is a graph: the steps are boxes and the connections are arrows
from the step that makes a value to the step that uses it. A step reads only
from steps above it, so an arrow never leads back to where it started. The
runner starts a step once every value it reads exists, so the order comes
from the connections, not from the order of the list. Two steps that do not
read from each other may run at the same time.

Sophios checks the whole workflow before anything runs. Every problem has a
code, and its first digit says when it was found:

| Code | Found when |
|---|---|
| `E1xx` | reading the file: is it well formed, and does every file it names exist? |
| `E2xx` | checking the workflow: is every name defined once and before its use, every type right, every required input given? |
| `E3xx` | writing for the target: can the target say every step? |
| `E4xx` | checking this machine, before a run: container engine, files, folders, programs |
| `E5xx` | the run itself |

`sophios --explain E203` says what a code means and how to fix it;
[Checks and errors](checks-and-errors.md) shows how to read a message.

## Moving between forms

Whatever workflow Sophios reads (a `.wic` file in either format, a CWL
file, a Nextflow process), it writes as a current `.wic` file that reads
back to the same workflow, or refuses with `E301` and names the part the
current format cannot say. `sophios import` does it from the command
line, and `write_wic()` from Python
([Converting between `.wic` and Python](converting.md)). Files in the old
`.wic` format have their own page:
[Moving from the old format](old-format.md).

The design of record behind these words, for developers, is the
[kernel specification](https://github.com/PolusAI/sophios/blob/master/design_docs/kernel_spec.md).

## Next

[Your first workflow](first-workflow.md) builds and runs a workflow from the
start.
