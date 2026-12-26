# Control Flow & Data Shaping

Real workflows fan out across sample lists, combine lists in lockstep or Cartesian products, group and join tables by sample ID, skip steps conditionally, and dispatch dynamically to different tools. Sophios provides a small, orthogonal set of typed control-flow and relational primitives that compile cleanly to **both** CWL v1.2 and Nextflow DSL2.

---

## Looping over lists (`each`)

`each` runs a step once per element of a `List` and collects the per-item results into a `List` in the exact same order.

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greet_many.py
:language: python
:caption: docs/cookbook/greet_many.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greet_many.wic
:language: yaml
:caption: docs/cookbook/greet_many.wic
```

:::
::::

### How item names and lambdas work

- **Port-matching item name:** If the item name in `.each(filename=...)` matches an input port of the step's tool, that port receives the item directly — no `.bind()` needed for it.
- **Record / custom binder name:** If you scatter over `List(Record(id=String, reads=File))`, give the item any fresh binder name (such as `sample`) and project fields inside `.bind(...)` and `.when(...)` via lambdas:

  ```python
  step = (
      Step("align", aligner)
      .each(sample=wf_in.samples)
      .when(lambda s: s.id != "blank")
      .bind(reads=lambda s: s.reads, sample_id=lambda s: s.id)
  )
  ```

  Remember **Rule 1** ([Architecture & Mental Model](../concepts/architecture-and-model.md#the-four-rules-of-sophios)): lambdas receive loop items **by position** in the order they were introduced; parameter names are never read, and a wrong parameter count fails immediately with `E102`.

### Lockstep vs. nested loops

- **One `.each(a=list1, b=list2)` call** walks `list1` and `list2` **in lockstep** (pairing `list1[i]` with `list2[i]`), producing a flat `List(Out)`.
- **Chaining a second `.each(...)` call** (or nesting `each:` inside `each:` in `.wic`) creates a **nested loop**, producing `List(List(Out))`. Combine with `flatten` if you need a single flat list afterwards.
- **All combinations (Cartesian product):** Use `product` followed by `.each(...)`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/scatter.py
:language: python
:caption: docs/cookbook/scatter.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/scatter.wic
:language: yaml
:caption: docs/cookbook/scatter.wic
```

:::
::::

### Filtering absent items (`drop_nulls`)

When an upstream step used `when:` or `on_failure: tolerate` inside a loop, its output type is `List(Opt(T))`. Pass `drop_nulls=True` (single list only) to skip `Null` entries and statically unwrap each surviving element to `T`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
summarize = (
    Step("summarize", report_tool)
    .each(bam=align.bam, drop_nulls=True)
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
summarize:
  run: report_tool
  each:
    bam: !* aligned_bams
    drop_nulls: true
```

:::
::::

Passing `drop_nulls=True` on a plain `List(T)` (not `List(Opt(T))`) or on multiple lists fails immediately with `E203` / `E102`. To compact a `List(Opt(T))` into a `List(T)` directly as its own step (without running a tool per element), use `Step.drop_nulls("valid", align.bam)` / `drop_nulls: !* aligned_bams`.

---

## Conditional execution (`when`)

`when` guards a step with a pure, terminating `Bool` predicate. When the predicate evaluates to `false`, the step does not execute and evaluates to `Null`, so the step's output type is automatically wrapped in `Opt(...)`.

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greeting_if.py
:language: python
:caption: docs/cookbook/greeting_if.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greeting_if.wic
:language: yaml
:caption: docs/cookbook/greeting_if.wic
```

:::
::::

### Allowed predicate operators

Predicates live in the Kernel (`Pred`) so they can be statically type-checked and lowered cleanly to both CWL JavaScript and Nextflow Groovy without side effects or divergence:

| Category | `.wic` syntax | Python (`_SymExpr`) | Allowed operand types |
|---|---|---|---|
| Equality | `==`, `!=` | `==`, `!=` | Matching scalars (`Bool`, `Int`, `Float`, `String`), matching `Enum` members, or `Opt(T)` vs. `null` / `types.Null` |
| Null test | `x == null` | `x.is_null()` or `x == Null` | `Opt(T)` |
| Ordering | `<`, `<=`, `>`, `>=` | `<`, `<=`, `>`, `>=` | Matching `Int` or matching `Float` (no string ordering, no `Int`/`Float` mixing) |
| Boolean logic | `and`, `or`, `not` | `&`, `|`, `~` | `Bool` predicates |
| Field / index | `r.field`, `xs[0]`, `m["k"]` | `r.field`, `xs[0]`, `m["k"]` | `Record`, `List` (by `Int`), `Map` (by `String`) |

:::{admonition} Use `&`, `|`, `~` — never Python `and`, `or`, `not`
:class: warning

Python's `and`/`or`/`not` call `bool()` on their operands, which raises `E206` on symbolic handles. Use `(a > 0) & (b != "skip")` and `~flag`.
:::

---

## Exhaustive case dispatch (`match`)

Use `match` to branch on the runtime tag of an **`Enum`**, an **`Opt(T)`**, a **union (`File | Dir`)**, or a declared **`Sum`**. Unlike `if`/`elif` chains, Sophios statically verifies that **every** case is covered (`E205` if any arm is missing or unknown) and that all branches produce a compatible output type.

### Matching an `Enum`

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greeting_match.py
:language: python
:caption: docs/cookbook/greeting_match.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greeting_match.wic
:language: yaml
:caption: docs/cookbook/greeting_match.wic
```

:::
::::

### Matching an `Opt(File)` (`Some` / `Null`)

Inside the `Some` arm, the matched variable is automatically **narrowed** from `Opt(File)` to `File` — no unsafe cast needed. Passing `types.Null` (or `null` in `.wic`) in the `Null` arm means "run nothing and return `Null`":

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/optional_file.py
:language: python
:caption: docs/cookbook/optional_file.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/optional_file.wic
:language: yaml
:caption: docs/cookbook/optional_file.wic
```

:::
::::

### Match key rules (zero strings in Python)

| Matched type | Python `Step.match` table keys | `.wic` `cases:` keys |
|---|---|---|
| `class Mode(Enum)` | `Mode.Fast`, `Mode.Careful` | `Fast:`, `Careful:` |
| `Opt(T)` | `types.Some`, `types.Null` | `Some:`, `Null:` |
| Union `File \| Dir` | `types.File`, `types.Dir` | `File:`, `Dir:` |
| `shape = Sum(circle=Float, square=Float)` | `shape.circle`, `shape.square` | `circle:`, `square:` |

---

## Multi-branch conditionals (`choose`)

When dispatch depends on arbitrary boolean predicates rather than a sum tag (for example thresholds like `depth > 50` vs. `depth > 10`), use `choose`. Branches are evaluated top to bottom and the final `else` (`default=`) is mandatory so every path is total:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
mode = Step.choose(
    "pick_mode",
    (wf_in.depth > 50, "strict"),
    (wf_in.depth > 10, "standard"),
    default="lenient",
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
pick_mode:
  choose:
    - when: depth > 50
      then: strict
    - when: depth > 10
      then: standard
    - else: lenient
  out: !& mode
```

:::
::::

Branches in `choose` can either return values (`then:`) or invoke tools/subworkflows (`run:` — in Python, pass the `Tool` or `Workflow` object directly and call `.bind(...)` on the resulting step).

---

## Relational data shaping (`product`, `flatten`, `drop_nulls`, `group_by`, `join`)

Bioinformatics and imaging pipelines frequently need to pair sample metadata with outputs, group replicates by patient ID, or join two cohorts on a sample key without writing ad-hoc Python wrapper containers. Sophios builds these pure relational steps directly into the Kernel (for lockstep pairing, pass multiple lists directly to `.each(a=..., b=...)` / `each:`):

| Operation | Input type(s) | Output type | Purpose |
|---|---|---|---|
| `product` | `List(T0)`, `List(T1)`, … | `List(Record(_0: T0, _1: T1, ...))` | Cartesian product of lists |
| `flatten` | `List(List(T))` | `List(T)` | Collapse one level of nested scatter output |
| `drop_nulls` | `List(Opt(T))` | `List(T)` | Drop `Null` entries and unwrap surviving elements |
| `group_by` | `List(Record(...))` + `Int`/`String` key | `List(Record(key: K, items: List(Row)))` | Group rows by key, preserving first-seen order |
| `join` | Two `List(Record(...))` + matching `Int`/`String` keys | `List(Record(key: K, left: L, right: R))` | Inner-join two tables on matching keys |

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Step

by_patient = Step.group_by(
    "by_patient", wf_in.samples, key=lambda r: r.patient_id
)
matched = Step.join(
    "matched", wf_in.bams, wf_in.clinical, on=lambda a, b: (a.sample_id, b.id)
)
flat_reports = Step.flatten("flat_reports", nested_qc.report)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
steps:
  by_patient:
    group_by:
      over: !* samples
      key: patient_id
    out: !& grouped
  matched:
    join:
      left: !* bams
      right: !* clinical
      on: [sample_id, id]
    out: !& joined
  flat_reports:
    flatten: !* nested_reports
    out: !& reports
```

:::
::::

In Python, relational steps return a regular `Step` whose whole value can be passed directly (for example `.each(row=matched)`).
