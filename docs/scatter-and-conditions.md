# Loops, conditions and matches

After this page you will be able to run a step once per sample, run a step
only when a condition holds, and choose which tool a step runs from a
setting. Each is one key on a step in `.wic`, and one method in Python.

| You want to | `.wic` | Python |
|---|---|---|
| run a step once per item of a list | `each:` | `.each(...)` |
| run a step only when something is true | `when:` | `.when(...)` |
| run one of several tools, chosen by a value | `match:` | `Step.match(...)` |

[Words used in these pages](words.md) defines a [loop](words.md#loop-each),
a [condition](words.md#condition-when) and a [match](words.md#match).

## Run a step once per item

Save this pair as `greet_many.wic` and `greet_many.py`. It runs the greeting
for three people:

```{literalinclude} cookbook/greet_many.wic
:language: yaml
:caption: greet_many.wic
```

```{literalinclude} cookbook/greet_many.py
:language: python
:caption: greet_many.py
```

Run either form:

```bash
sophios --yaml greet_many.wic --run_local
```

```bash
python greet_many.py
```

Each step ran three times, and the output folder holds `alice.txt`,
`bob.txt` and `carol.txt`, each with its own greeting. A step that loops
gives back a list, one item per run, so `output_greet_many.json` lists
`cat`'s three results under one name:

```text
    "messages": [
        "Hello, Alice\n",
        "Hello, Bob\n",
        "Hello, Carol\n"
    ],
```

### How `each` reads

`each:` reads like `in:`: the name on the left is one item of the list on
the right.

- `touch` has an input called `filename`, so `filename: !* filenames` gives
  each run one file name.
- `append` has no input called `row`, so `row` is only a name for one item.
  `paired` made each item a record of two fields, `_0` and `_1`, and
  `append`'s `in:` picks them: `file: !* row._0`, `str: !* row._1`.

In Python, `.each(filename=inp.filenames)` says the same. For `append`, the
value of each input is a **function of the item**: `lambda r: r._0` is
called once, when the step is built, with a placeholder for the item, and
what it returns, `row._0`, is what Sophios writes in the `.wic`. The
function gets the items by position, so its parameter's name does not
matter. Do not reuse the name given to `.each` (`row`): a different name,
such as `r`, keeps the two from being mistaken for one thing.

### Walk two lists together

Lists named side by side under one `each:` walk together: the first item
with the first, the second with the second. `append` could take the files
and the lines that way, with no `paired` step (an excerpt):

```yaml
  append:
    run: append.cwl
    each:
      file: !* empty_files
      str: !* lines
    out:
      file: !& greeting_files
```

```python
append = Step('append', append_tool).each(file=touch.outputs.file, str=inp.lines)
```

The lists must be the same length.

### Pick the fields of an item

Most real lists are lists of records: one record per sample, with its id
and its files. Here each sample has an id and a file of notes, and `count`
counts the words of every sample's notes, except the sample called `blank`
(an excerpt; `word_count.cwl` is the tool from
[Connecting steps](connecting-steps.md)):

```yaml
workflow: count_notes
inputs:
  samples: 'List(Record(id: String, notes: File))'
steps:
  count:
    run: word_count.cwl
    each:
      sample: !* samples
    when: sample.id != "blank"
    in:
      text: !* sample.notes
    out:
      counts: !& counts
outputs:
  counts: !* counts
```

```python
wf_in = types.Inputs(samples=types.List(types.Record(id=types.String, notes=types.File)))
count = (
    Step('count', word_count)
    .each(sample=wf_in.samples)
    .when(lambda s: s.id != 'blank')
    .bind(text=lambda s: s.notes)
)
count_notes = Workflow('count_notes', steps=[count], outputs=types.Outputs(counts=count.outputs.counts))
```

The same function of the item works for any value a step takes: in
`.bind`, in `.each`, and in `.when`. It may also use other handles from
your code, such as a workflow input: `.when(lambda d: d > wf_in.floor)` is
written `when: n > floor`, where `n` is the name `.each` gave the item.

### A loop inside a loop

An `each:` inside an `each:`, or a second `.each(...)`, is a loop inside a
loop: the step runs for every combination, and its outputs are grouped by
the item of the outer loop. Here each sample has several files of notes,
and `count` runs once per file of each sample. `flatten` then makes the
grouped counts one flat list (an excerpt):

```yaml
workflow: count_all
inputs:
  samples: 'List(Record(id: String, notes: List(File)))'
steps:
  count:
    run: word_count.cwl
    each:
      sample: !* samples
      each:
        text: !* sample.notes
    out:
      counts: !& grouped
  all_counts:
    flatten: !* grouped
    out: !& counts
outputs:
  counts: !* counts
```

```python
wf_in = types.Inputs(samples=types.List(types.Record(id=types.String, notes=types.List(types.File))))
count = Step('count', word_count).each(sample=wf_in.samples).each(text=lambda s: s.notes)
all_counts = types.flatten('all_counts', count.outputs.counts)
count_all = Workflow('count_all', steps=[count, all_counts], outputs=types.Outputs(counts=all_counts.output))
```

The inner list is a function of the outer item: `lambda s: s.notes` in
Python, `!* sample.notes` in `.wic`. Two lists that do not depend on each
other make every pair the same way. The `scatter` pair in the
[Cookbook](cookbook.md) does it with a `product` step instead.

### Skip the items that are missing

A list can hold items that are absent: the outputs of a step that did not
run for some samples, for example. `drop_nulls: true` inside the `each:`
block, or `.each(..., drop_nulls=True)` in Python, skips them. It takes one
list.

## Run a step only when asked

Save this pair as `greeting_if.wic` and `greeting_if.py`:

```{literalinclude} cookbook/greeting_if.wic
:language: yaml
:caption: greeting_if.wic
```

```{literalinclude} cookbook/greeting_if.py
:language: python
:caption: greeting_if.py
```

`when: show` runs `cat` only when the workflow input `show` is true; in
Python, `.when(inp.show)`. Give `show` a value in `job.yml`:

```yaml
show: true
```

and run either form:

```bash
sophios --yaml greeting_if.wic --inputs_file job.yml --run_local
```

```bash
python greeting_if.py
```

Both read the greeting back. Now set `show: false` and run again. Both
succeed, and the runner's log says:

```text
INFO [workflow ] starting step cat
INFO [step cat] will be skipped
INFO [step cat] completed skipped
```

A step that did not run gives no value, and `output_greeting_if.json` holds:

```text
    "message": null,
```

A condition can be a workflow input of type `Bool`, a comparison such as
`sample.id != "blank"` or `n > floor`, or `and`, `or` and `not` of them. In
Python a condition that looks at an item is a function of the item, as in
`count_notes` above. A step that reads the outputs of a step with a
condition must accept a missing value: its input must be optional.

## Choose which tool runs

A **match** runs one of several tools, chosen by a value. Here the workflow
input `count` says whether to count the greeting's words or its lines.
`line_count.cwl` is `word_count.cwl` with `wc -l` in place of `wc -w`, and
both give back `counts`:

```{literalinclude} cookbook/greeting_match.wic
:language: yaml
:caption: greeting_match.wic
```

```{literalinclude} cookbook/greeting_match.py
:language: python
:caption: greeting_match.py
```

`count` is an Enum: a value that is one of a fixed set of names, here
`Words` or `Lines`, and `Words` unless the run says otherwise. `match:` names the value to match under `on:`, and one
case per name under `cases:`. Each case says only what runs. The step's
`in:`, `each:` and `when:` sit beside `match:` and reach every case, so
`text: !* greeting_file` goes to whichever tool runs. To count lines, save
`job.yml` as:

```yaml
count: Lines
```

and run either form:

```bash
sophios --yaml greeting_match.wic --inputs_file job.yml --run_local
```

```bash
python greeting_match.py
```

`counts.txt` in the output folder starts with `1`: the greeting is one
line.

### The keys of a match

A match is keyed by the cases of the type it matches. In Python each key is
the object that names the case where the type was declared; in `.wic` it is
the case's name:

| Matched value | Python keys | `.wic` cases |
|---|---|---|
| an Enum, `class Count(types.Enum)` | `Count.Words`, `Count.Lines` | `Words`, `Lines` |
| an optional value, `Opt(File)` | `types.Some`, `types.Null` | `Some`, `Null` |
| a file or a folder, `File \| Dir` | `types.File`, `types.Dir` | `File`, `Dir` |
| a declared `Sum`, `Shape = types.Sum(circle=types.Float, square=types.Float)` | `Shape.circle`, `Shape.square` | `circle`, `square` |

A string is never a key in Python. A case may also give a plain value, or
be `null` (`None` in Python) for "nothing runs"; the step's outputs are then
optional.

When a step gives the matched value itself to an input, each case gets
what that case carries. Here `notes` is an optional file, and `count` counts its words when
there is one (an excerpt):

```yaml
  count:
    match:
      on: !* notes
      cases:
        Some: {run: word_count.cwl}
        Null: null
    in:
      text: !* notes
    out:
      counts: !& counts
```

```python
count = Step.match('count', wf_in.notes, {types.Some: word_count, types.Null: None}).bind(text=wf_in.notes)
```

In the `Some` case, `notes` is the file itself.

`Step.choose` (`choose:` in `.wic`) runs the first tool whose condition
holds, in order, and a default when none does; the
[`.wic` reference](wic-reference.md#match-and-choose) gives its form.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `E203`, `each` needs a List | gave `each:` a single value | give it a list, or bind the value under `in:` |
| `E201` naming an item | used a name under `in:` or `when:` that `each:` did not give | use the name on the left of `each:` |
| `E202`, a port already gets an item from `.each` | gave one input both an item and a value | keep one of the two |
| `E102`, the function takes 2 parameters, but there are 1 items | wrote a function with a different number of parameters than there are items | take one parameter per item, in the order `.each` named them |
| `E205`, a match key is not a case | keyed a match by a string or by another type's case | key it by the matched type's own cases, as the table above shows |
| `E205`, a match is missing a case | left out a case of the matched type | give every case, using `null` (`None`) where nothing runs |
| `E203`, a type mismatch in a case | gave two cases tools whose outputs differ | give every case tools with the same outputs |

## Next

The records that `zip` made, and the lists a loop gives back, are types. In
[Types and records](types-and-records.md) you will see the types Sophios
checks, group and join lists of records, and feed one input from two
steps.
