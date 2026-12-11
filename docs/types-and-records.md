# Types and records

After this page you will be able to read the type of any input or output,
fix a value or a connection whose type does not fit, feed one input from
several steps, and group or join lists of records.

## Every value has a type

Every [input](words.md#input) and [output](words.md#output) has a type, and
Sophios checks each value and each connection against it before anything
runs. These are the types, written as `.wic` writes them; in Python each is
in `sophios.api.python.types`, under the same name:

| Type | A value of it is |
|---|---|
| `Bool`, `Int`, `Float`, `String` | `true`, `7`, `0.5`, `Hello` |
| `File`, `Dir` | a file, a folder |
| `List(File)` | a list of files, all of one type |
| `Opt(File)` | a file, or nothing |
| `Record(id: String, reads: File)` | a record: named fields, each of its own type |
| `Enum(Fast, Careful)` | one of a fixed set of names |
| `File \| Dir` | a file or a folder |
| `Sum(circle: Float, square: Float)` | one of several named cases, each carrying a value |
| `Map(Int)` | names, each with a value of one type |
| `Any` | anything; see below |

A CWL tool keeps the types it declares: `File[]` is `List(File)`, `File?` is
`Opt(File)`, and `string` is `String`.

A type must match exactly. Sophios converts a value only where nothing is
lost: a value into an optional input of its type, and a name into an Enum
that declares it ([Inputs and values](inputs-and-values.md#the-type-of-a-value)).
Anything else is `E203`, at the line of the `.wic` file, or of the Python
script, that made it.

`Any` takes anything, but a value goes into `Any` or comes out of it only
where the workflow says so: with a `box` step to put a value in, and an
`unbox` step, which names the type, to take it out. So a value never loses
its type by accident.

## Feed one input from several steps

Some tools take several files at once: a tool that joins files, merges
tables or compares samples. Its input is a list, `List(File)`, and the files
come from several steps. Here two steps each make a file, and a third joins
them with `cat`:

```{literalinclude} cookbook/record.wic
:language: yaml
:caption: record.wic
```

```{literalinclude} cookbook/record.py
:language: python
:caption: record.py
```

The joining tool, `concat.cwl`, sits beside the workflow. Its one input,
`files`, is a `List(File)`, and its value is a list of the two outputs:
`[!* empty, !* hello]` in `.wic`, `[touch.outputs.file, echo.outputs.stdout]`
in Python. Run either form:

```bash
sophios --yaml record.wic --run_local
```

```bash
python record.py
```

`joined.txt` in the output folder reads `Hello`: the empty file, then the
line `echo` wrote, in the order the list names them.

## Records

A record holds named fields. A step picks a field with a dot: `!* sample.id`
in `.wic`; in Python, a function of the item, `lambda s: s.id`
([Loops, conditions and matches](scatter-and-conditions.md#pick-the-fields-of-an-item)).

Three steps make lists of records from lists:

| Step | Makes | Each record has |
|---|---|---|
| `zip` | one record per position, from lists of the same length | `_0`, `_1`, ... |
| `product` | one record per combination of the lists' items | `_0`, `_1`, ... |
| `group_by` | one record per value of a field, in the order first seen | `key`, and `items`, the records with that value |
| `join` | one record per pair of a left and a right record whose fields are equal | `key`, `left` and `right` |

### Group and join records

Here `rows` is a list of records, one per sequencing run, each with the id
of its sample and its reads; `meta` is a list of records, one per sample,
with a note. `by_sample` groups the runs by sample, and `with_meta` pairs
each run with the note of its sample (an excerpt):

```yaml
  by_sample:
    group_by:
      over: !* rows
      key: id
    out: !& runs_per_sample
  with_meta:
    join:
      left: !* rows
      right: !* meta
      on: [id, sample]
    out: !& runs_with_notes
```

```python
wf_in = types.Inputs(
    rows=types.List(types.Record(id=types.String, reads=types.File)),
    meta=types.List(types.Record(sample=types.String, note=types.String)),
)
by_sample = types.group_by('by_sample', wf_in.rows, key=lambda r: r.id)
with_meta = types.join('with_meta', wf_in.rows, wf_in.meta, on=lambda a, b: (a.id, b.sample))
```

`key=` is a function of one row, and returns the field to group by:
`lambda r: r.id` is written `key: id`. `on=` is a function of a left row
and a right row, and returns the field of each to compare:
`lambda a, b: (a.id, b.sample)` is written `on: [id, sample]`. When both
fields have the same name, `.wic` may write it once: `on: id`. The field
must be an `Int` or a `String`.

## What can go wrong

| What you see | What you did | How to fix it |
|---|---|---|
| `E203` at a value | wrote a value of another type, such as `7` for a `String` | write a value of the input's type, such as `'7'` |
| `E203` at a `!*` | connected an output of one type to an input of another | connect an output of the right type, or add a step that turns one into the other |
| `E203`, `group_by` takes a function that returns one field of each row | gave `key=` a function that returns something else, such as the row itself or a string | return a field of the row: `lambda r: r.id` |
| `E504` when the run reaches an `unbox` step | took a value out of `Any` as a type it does not have | name the type the value has |

## Next

Your workflow has grown. In [Subworkflows](subworkflows.md) you will take
the part that makes the greeting and use it as one step of a larger
workflow.
