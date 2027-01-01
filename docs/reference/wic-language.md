# `.wic` Language Reference (0.2.0)

This page is the complete syntax and schema reference for `0.2.0` `.wic` files. A `.wic` file is YAML 1.2 describing either a **workflow** (top-level key `workflow:`) or a **tool** (top-level key `tool:`).

Validate any `.wic` file without executing it:

```bash
sophios check my_workflow.wic
```

---

## Complete workflow example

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
  annotated:
    run: annotate_summary
    each:
      sample: !* samples
      summary: !* summaries
    in:
      id: !* sample.id
      summary: !* summary
    out:
      row: !& rows
  tidy:
    run: tidy
    when: report
    after: [control]
    in:
      table: data/header.csv
    out:
      cleaned: !& final_table
outputs:
  setting: !* setting
  control: !* control_summary
  rows: !* rows
  table: !* final_table
```

---

## Identifiers & tags

- **Identifiers** (`workflow`, `tool`, step names, port names, record fields, sum labels) match `^[A-Za-z_][A-Za-z0-9_]*$` and may not be reserved words (`true`, `false`, `null`, `and`, `or`, `not`). Input port names additionally reserve `each` and `drop_nulls`.
- **`!& name`** binds a step output to a lexically scoped variable.
- **`!* name`** (or `!* name.field`) reads an input, loop item, or earlier `!&` binding.
- **`!ii path`** explicitly tags an in-place `File` or `Dir` literal path (also accepted as a plain string when bound to a `File`/`Dir` port).

---

## Type syntax

| Type | `.wic` spelling | Notes |
|---|---|---|
| Scalars | `Bool`, `Int`, `Float`, `String` | Strict equality; no silent coercion |
| Unit | `Unit` | Shorthand for `Record()` |
| File | `File`, `File(bio/bam)`, `File(chem/pdb \| edam/format_2033)`, `File(bio/fastq, enc=gzip)`, `File(bio/bam, companions=[.bai])` | Slash-prefixed format set (`\|` union on inputs/workflows; tool outputs take 0 or 1 format); `enc` ∈ `{gzip, bgzip, zstd}` |
| Directory | `Dir`, `Dir(bio/zarr)`, `Dir(of=File(image/tiff))` | Either format or `of=`, never both |
| List / Map | `List(T)`, `Map(T)` | Quote YAML strings containing `: ` |
| Optional | `Opt(T)` | Shorthand for `Sum(Null: Unit, Some: T)` |
| Enum | `Enum(Fast, Careful)` | Shorthand for `Sum(Fast: Unit, Careful: Unit)` |
| Union | `File \| Dir` | Shorthand for `Sum(File: File, Dir: Dir)` |
| Record | `'Record(id: String, reads: File)'` | Closed labeled product |
| Sum | `'Sum(circle: Float, square: Float)'` | Closed labeled tagged union |
| Dynamic | `Any` | Explicit `box:` / `unbox:` boundary |
| Default value | `Int = 20`, `Enum(Fast, Careful) = Careful`, `Opt(Int) = null` | Validated statically at Stage 1/2 |

---

## Step kinds (`steps.<name>:`)

Every step must contain **exactly one** of these 11 operational keys:

| Key | Purpose | Output shape |
|---|---|---|
| `run:` | Invoke a `.wic`, `.cwl`, `.nf#PROC`, `std/` tool, or inline `tool:`/`workflow:` document | Target's output record |
| `pipe:` | Inline scoped pipeline of named steps (`<step_name>: {run: ...}`) with private intermediates | Unread inner step outputs |
| `match:` | Exhaustive case dispatch on `Enum`, `Opt`, union, or `Sum` (`on:` + `cases:`) | Common branch type (or `Opt(...)` if any arm is `null`) |
| `choose:` | Ordered predicate branches (`- when: <pred>` + `then:`/`run:`, ending with `- else:`) | Common branch type |
| `flatten:` | `List(List(T)) -> List(T)` | `List(T)` |
| `drop_nulls:` | `List(Opt(T)) -> List(T)` | `List(T)` |
| `product:` | Cartesian product of 1+ lists | `List(Record(_0: T0, ...))` |
| `group_by:` | `{over: !* rows, key: field}` on `List(Record)` (`Int`/`String` key) | `List(Record(key: K, items: List(Row)))` |
| `join:` | `{left: !* a, right: !* b, on: key \| [lk, rk]}` inner join | `List(Record(key: K, left: L, right: R))` |
| `box:` | Wrap value into `Any` | `Any` |
| `unbox:` | `{value: !* x, as: Type}` runtime-checked narrow (`E504` on mismatch) | `Type` |

Modifiers allowed alongside steps: `title:`, `in:`, `out:`, `each:` (lockstep, nested, `drop_nulls: true`), `when:` (pure predicates: comparisons, `and`/`or`/`not`, indexing, `len(list_or_map)`, `has(map, key)`), `on_failure: tolerate` (or `{tolerate: [1, "2-10"]}` / `{tolerate: "any"}`), `after: [step_a]`, `labels: [gpu]`.

---

## Tool body & capture syntax (`tool:`)

A `tool:` document requires **exactly one** of:

- `command: prog --opt {x} {flag: --quiet} {opt_arg: --k {opt_arg}} {xs: --tag {xs}}`
- `entrypoint: --arg {x}`
- `script: | ...` (or `script: {interp: [python3, -u], body: | ...}`)
- `python: pkg.mod.fn` (typed Python `CodeTask`; `env:` and explicit output captures are disallowed; `secrets: [NAME]` is supported on all tool modes)

Workdir staging (`stage:`) accepts `{input: port, as: "rel/path", writable: false}`, `{name: "rel/path", text: "..."}`, and `{data: port, as: "rel/path"}` (`StageData`: raw UTF-8 for `String`, canonical JSON otherwise; non-path inputs only).

Output declarations pair type and capture source (`name: Type = source`):

- `stdout`, `stderr`
- `path("rel/path")`
- `glob("*.bam")` (sorted in Unicode code-point order)
- `read(stdout)`, `read(stderr)`, `read("rel/file.txt")`

---

## Live JSON Schema tables

The tables below are rendered directly from `src/sophios/surface/schema.py` during this documentation build:

<!-- wic-schema-tables -->
