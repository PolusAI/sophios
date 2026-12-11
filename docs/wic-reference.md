# The `.wic` reference

This page lists every key a `.wic` file may hold and what it means. Use it
to look up a key while you write; the pages under **Write workflows** teach
the same keys one at a time, with examples that run.
[Words used in these pages](words.md) defines the words this page uses.

This page describes the current language. A file in the old format, which
starts with `steps:` and has no `workflow:` or `tool:`, is described in
[Moving from the old format](old-format.md).

To check a file, and that this machine can run it, without running it:

```bash
sophios --yaml qc_report.wic --check
```

Every problem has a code. `sophios --explain E203` says what a code means,
and [Error codes](error_codes.md) lists them all.

## A file

A `.wic` file is YAML. It is either a **workflow**, when it has the key
`workflow:`, or a **tool**, when it has the key `tool:`. The value of that
key is the name: letters, digits and `_`, not starting with a digit.

The examples on this page are four files, kept side by side: a workflow,
`qc_report.wic`, and the three tools it runs, `count_reads.wic`,
`count_quick.wic` and `tidy.wic`. They load as written; `qc_report.wic`
also reads `data/control.fq` and `data/header.csv` beside it.

```yaml
workflow: qc_report
title: Count the reads of each sample
inputs:
  samples: 'List(Record(id: String, reads: File))'
  mode: Enum(Fast, Careful) = Careful
  floor: Int = 20
  report: Bool = true
steps:
  count:
    title: Count reads
    run: count_reads
    each:
      sample: !* samples
    in:
      reads: !* sample.reads
      min_length: !* floor
    on_failure: tolerate
    labels: [high_cpu]
    out:
      summary: !& summaries
  control:
    match:
      on: !* mode
      cases:
        Fast: {run: count_quick}
        Careful: {run: count_reads}
    in:
      reads: data/control.fq
    out:
      summary: !& control_summary
  setting:
    choose:
    - when: floor > 50
      then: strict
    - else: relaxed
    out: !& setting
  paired:
    zip:
    - !* samples
    - !* summaries
    out: !& rows
  tidy:
    run: tidy
    when: report
    after: [control]
    in:
      table: data/header.csv
    out:
      clean: !& table
outputs:
  rows: !* rows
  control: !* control_summary
  setting: !* setting
  table: !* table
```

| Code | When | Fix |
|---|---|---|
| `E101` | the file is not valid YAML, or a key appears twice in one mapping | correct the YAML at the line shown; keep one of the two keys |
| `E102` | a key this page does not list, or a value of the wrong shape | use the keys and shapes below |

## A workflow

| Key | Value |
|---|---|
| `workflow` | the workflow's name |
| `title` | a title for drawings and messages; optional |
| `inputs` | the workflow's inputs: a name and a type for each ([Types](#types)) |
| `steps` | the steps, each under its own name ([Steps](#steps)) |
| `outputs` | the workflow's outputs: a name and `!* name` for each |

Steps are read from the top down. A step may read only what the workflow's
inputs and the steps above it give.

## Types

A type is written as text:

| Type | Means |
|---|---|
| `Bool`, `Int`, `Float`, `String` | a true-or-false value, a whole number, a decimal number, text |
| `File`, `Dir` | a file, a folder |
| `File(bio/fastq)` | a file in a named format |
| `List(T)` | a list of values of type `T` |
| `Opt(T)` | a value of type `T`, or nothing |
| `Record(id: String, reads: File)` | named fields, each of its own type |
| `Enum(Fast, Careful)` | one of a fixed set of names |
| `File \| Dir` | one of several types; the cases are named by their type word |
| `Sum(circle: Float, square: Float)` | one of several named cases, each carrying a value |
| `Map(T)` | names, each with a value of type `T` |
| `Any` | anything; a value goes in with a `box` step and out with an `unbox` step |
| `Unit` | no value |

An input may have a default after `=`: `floor: Int = 20`. A type that holds
`:` must be quoted, because YAML reads `:` itself:
`samples: 'List(Record(id: String, reads: File))'`.
[Types and records](types-and-records.md) explains each type.

## Values

Under `in:`, each input of the step gets one value:

| Written | Means |
|---|---|
| `20`, `Hello`, `[a, b]`, `{x: 1}` | this value, written in place |
| `data/control.fq` on a `File` or `Dir` input | this file or folder, read from the folder of the `.wic` file |
| `!ii data/control.fq` | the same; `!ii` says plainly that the value is written in place |
| `!* floor` | the workflow input, step output or item named `floor` |
| `!* sample.reads` | the field `reads` of the record named `sample` |

YAML decides the type of a value: `7` is a number and `'7'` is text.
[Inputs and values](inputs-and-values.md) explains values written in place.

| Code | When | Fix |
|---|---|---|
| `E201` | `!*` names nothing given above | correct the name, or move the step that gives it above |
| `E203` | a value or a `!*` has another type than the input | give a value of the input's type |
| `E203` | the step's tool has no input of that name | use a name the message lists |
| `E204` | a required input has no value | give it one |

## Steps

Each step does one thing, named by one of these keys:

| Key | The step |
|---|---|
| `run` | runs a tool or a workflow |
| `match` | runs one of several tools, chosen by a value |
| `choose` | runs the first tool, or gives the first value, whose condition holds |
| `flatten`, `zip`, `product`, `group_by`, `join`, `box`, `unbox` | reshapes values ([Value steps](#value-steps)) |

and may also have:

| Key | Value |
|---|---|
| `in` | a value for each input ([Values](#values)) |
| `out` | a name for each output: `summary: !& summaries` |
| `each` | the lists the step loops over ([Loops](#loops-each)) |
| `when` | a condition; the step runs only when it holds ([Conditions](#conditions-when)) |
| `on_failure` | `tolerate`: a run that exits with code 1 gives no value instead of stopping the workflow; `{tolerate: [1, 2]}` names the exit codes |
| `after` | steps to wait for, when the step reads nothing from them: `after: [control]` |
| `labels` | words that say what the step needs, such as `high_cpu` or `gpu` |
| `title` | a title for drawings and messages |

| Code | When | Fix |
|---|---|---|
| `E102` | a step has none of `run`, `match`, `choose` and the value steps, or two of them | give it exactly one |
| `E202` | two outputs are given one name with `!&` | give each its own name |

### `run`

`run:` names the tool or workflow the step runs. The ending of the name
decides what it is:

| `run:` | Means |
|---|---|
| `count_reads` | the `.wic` file `count_reads.wic` |
| `tools/count.v2` | the `.wic` file `tools/count.v2.wic` |
| `word_count.cwl` | a CWL file |
| `align.nf#ALIGN` | the process `ALIGN` in a Nextflow file |
| `{tool: ..., ...}` | a whole tool written in place |
| `{workflow: ..., ...}` | a whole workflow written in place |

Sophios looks beside the `.wic` file, then in the folders that the nearest
`sophios.toml` lists, then among its own tools
([Steps and tools](steps-and-tools.md#name-the-tool-a-step-runs)).

| Code | When | Fix |
|---|---|---|
| `E104` | no file of that name is found | correct the name, or add its folder to `sophios.toml` |
| `E207` | an old-format file calls a current one | turn the old file into the current language with `sophios import` |

### Loops (`each`)

`each:` reads like `in:`: the name on the left is one item of the list on
the right.

```yaml
    each:
      sample: !* samples
```

- A name that is an input of the tool gives that input one item per run.
  Any other name is a name for the item, read under `in:` or `when:`.
- Names side by side walk their lists together, first with first.
- An `each:` inside the `each:` is a loop inside a loop, grouped by the
  item of the outer loop.
- `drop_nulls: true` inside the block skips the items that are absent. It
  takes one list.
- The step's outputs are lists, one item per run.

No input of a tool may be called `each` or `drop_nulls`.
[Loops, conditions and matches](scatter-and-conditions.md) teaches `each`.

| Code | When | Fix |
|---|---|---|
| `E203` | a list name names something that is not a list | give `each:` a list |
| `E202` | one input gets both an item and a value under `in:` | keep one |
| `E102` | a tool input is called `each` or `drop_nulls` | rename it |

### Conditions (`when`)

`when:` is a condition, written as text:

| Written | Means |
|---|---|
| `report` | the `Bool` named `report` is true |
| `floor > 50` | a comparison: `==`, `!=`, `<`, `<=`, `>`, `>=` |
| `sample.id != "blank"` | a field of an item, compared to text in double quotes |
| `mode == .Fast` | an Enum value is the case `Fast` |
| `name == null` | an optional value is absent |
| `report and not (floor < 3) or name == null` | `and`, `or`, `not` and brackets |

A step that does not run gives no value, so its outputs are optional.

| Code | When | Fix |
|---|---|---|
| `E201` | the condition names nothing given above | correct the name |
| `E206` | the condition is not true-or-false, or compares values of two types | compare values of one type |

### Match and choose

`match:` runs one of several tools, chosen by a value:

```yaml
    match:
      on: !* mode
      cases:
        Fast: {run: count_quick}
        Careful: {run: count_reads}
```

- `on:` is the value matched.
- `cases:` has one entry per case of the value's type: the Enum's names
  (`Fast`), `Some` and `Null` for an optional value, `File` and `Dir` for a
  file or a folder, and the case names of a `Sum`.
- A case is `{run: tool}`, a plain value, or `null` for "nothing runs".
- `in:`, `each:` and `when:` sit beside `match:` and reach every case. An
  input goes to each case whose tool has it.
- Under `in:`, `!*` of the matched value means, in each case, what that
  case carries: in the `Some` case of an `Opt(File)`, the file.
- Every case that runs a tool must give the same outputs. When one case is
  `null`, the outputs are optional.

`choose:` is a list of conditions, tried in order, ending with `else:`:

```yaml
    choose:
    - when: floor > 50
      then: strict
    - else: relaxed
```

Each entry is `{when: condition, run: tool}` or
`{when: condition, then: value}`; the `else:` entry is `{run: tool}`, a
value, or `null`.

| Code | When | Fix |
|---|---|---|
| `E205` | a case is missing, or a key is not a case of the matched type | give one case for each case of the type, by its name |
| `E203` | the matched value has no cases, or two cases give different outputs | match an Enum, an `Opt`, a union or a `Sum`; give every case tools with the same outputs |

### Value steps

These steps run no tool; they reshape values. Each gives one value, named
with `out: !& name`:

| Step | Written | Gives |
|---|---|---|
| `flatten` | `flatten: !* grouped` | a list of lists as one list |
| `zip` | `zip: [!* samples, !* summaries]` | one record per position, fields `_0`, `_1`, ... |
| `product` | `product: [!* greetings, !* targets]` | one record per combination, fields `_0`, `_1`, ... |
| `group_by` | `group_by: {over: !* rows, key: id}` | one record per value of the field `id`: `key`, and `items` |
| `join` | `join: {left: !* rows, right: !* meta, on: [id, sample]}` | one record per pair whose fields are equal: `key`, `left`, `right` |
| `box` | `box: !* depth` | the value as `Any` |
| `unbox` | `unbox: {value: !* boxed, as: Int}` | an `Any` value as the type named |

`on: id` is short for `on: [id, id]`. [Types and records](types-and-records.md)
shows `group_by` and `join`.

| Code | When | Fix |
|---|---|---|
| `E203` | the value has another type than the step takes, such as `flatten` of a list that holds no lists | give the step a value of the type it takes |
| `E504` | the value an `unbox` step takes out is not of the type named | name the type the value has |

## Outputs of a workflow

```yaml
outputs:
  rows: !* rows
```

Each output names one value given above: a step's output, or the output of
a value step. [Connecting steps](connecting-steps.md#name-the-workflows-result)
explains why.

## A tool

A tool describes one program. Here are the two tools `qc_report` runs:

```yaml
tool: count_reads
container: debian:bookworm-slim
needs:
  cores: 2
  memory: 4 GiB
  time: 30 m
labels: [high_cpu]
inputs:
  reads: File
  min_length: Int = 20
  label: Opt(String)
  tags: List(String) = []
  quiet: Bool = false
outputs:
  report: File = glob("*.txt")
  summary: String = text(stdout)
command: "count -t {runtime.cores} {quiet: --quiet} {label: --label {label}} {tags: --tag {tags}} --min {min_length} {reads}"
```

```yaml
tool: count_quick
container: debian:bookworm-slim
inputs:
  reads: File
outputs:
  report: File = stdout
  summary: String = text(stdout)
command: wc -l {reads}
```

| Key | Value |
|---|---|
| `tool` | the tool's name |
| `container` | the container image the program runs in |
| `inputs` | a name and a type for each input, with a default after `=` |
| `outputs` | a name, a type and where the value comes from, for each output ([below](#where-an-output-comes-from)) |
| `command` | the command line ([below](#the-command)) |
| `entrypoint` | instead of `command`: the words given to the container image's own program; needs `container` |
| `script` | instead of `command`: a shell script ([below](#a-script)) |
| `env` | environment variables: `SEP: '{sep}'` sets `SEP` to the value of the input `sep` |
| `stage` | files to put in the working folder before the program starts ([below](#a-script)) |
| `stdin`, `stdout`, `stderr` | a file name for the program's input, output or error stream |
| `needs` | what the program needs: `cores`, `memory` (`4 GiB`), `disk`, `gpus`, `time` (`30 m`), `network` (`true`) |
| `labels` | words that say what the tool needs, such as `high_cpu` or `gpu` |

A tool has exactly one of `command`, `entrypoint` and `script`.

### Where an output comes from

| Written | The output is |
|---|---|
| `File = stdout`, `File = stderr` | what the program printed, as a file |
| `File = glob("*.txt")` | the file in the working folder that matches the pattern |
| `File = path("out/cfg.json")` | the file at that path in the working folder |
| `String = text(stdout)` | what the program printed, as text; also `text(stderr)`, `text("note.txt")` |

A path may hold an input: `path("{image.nameroot}.copy{image.nameext}")`.

### The command

The command is words separated by spaces, with no shell in between:

| Word | Means |
|---|---|
| `wc`, `--min`, `'two words'` | this text |
| `{reads}` | the value of the input `reads` |
| `{image.basename}`, `{image.nameroot}`, `{image.nameext}` | the file name of a file input, without its folder, its ending, or only its ending |
| `{quiet: --quiet}` | `--quiet`, when the `Bool` input `quiet` is true |
| `{label: --label {label}}` | `--label` and the value, when the optional input `label` has one |
| `{tags: --tag {tags}}` | `--tag` and the item, once for each item of the list `tags` |
| `{runtime.cores}`, `{runtime.memory}` | the cores and memory the run was given |
| `{{`, `}}` | a brace |

A command with `{name: ...}` in it must be quoted, because YAML reads `: `
itself. Inside `{tags: ...}` the input's own name means one item; inside
`{label: ...}` it means the value.

### A script

`script:` runs a shell script with bash, stopping at the first error. The
script reads its inputs from environment variables (`env:`) or from files
put in the working folder (`stage:`); a `{name}` in the script is text:

```yaml
tool: tidy
container: debian:bookworm-slim
inputs:
  table: File
  sep: String = ","
outputs:
  clean: File = path("clean.csv")
env:
  SEP: '{sep}'
stage:
- input: table
  as: input.csv
  writable: true
- text: "header\n"
  as: header.txt
script: |
  cat header.txt input.csv | tr "$SEP" "\t" > clean.csv
```

A `stage:` entry is `{input: name, as: file name}`, with `writable: true`
when the program changes the file, or `{text: ..., as: file name}`. To run
the script with another program, write `script: {interp: python3, body: ...}`.

[Writing tools in Python](tool-builder.md) builds a tool in Python, and
writes this file for you.

| Code | When | Fix |
|---|---|---|
| `E102` | a tool has none or two of `command`, `entrypoint` and `script`, or a `{name}` names no input | give exactly one; name an input the tool has |
| `E102` | `entrypoint:` without `container:` | add `container:` |
| `E203` | `{name: ...}` on an input that is not a `Bool`, an `Opt` or a `List`, or `String = stdout` without `text(...)` | use the form the table gives for the input's type |
