# Guided Pipeline: A Real Multi-Sample Workflow

The [Quickstart](quickstart.md) ran three steps in a straight line. Real scientific workflows are rarely straight lines: they process lists of structured sample records, skip blanks, dispatch to different algorithms based on configuration, survive an occasional failing sample, and fan results back together.

In this walkthrough you will build and inspect a realistic multi-sample QC workflow that exercises every core primitive of Sophios 0.2.0 — and see what happens when you introduce a deliberate bug.

---

## The pipeline architecture

Suppose you have a cohort of samples where each sample carries an `id` and a `reads` file, plus a run-level `mode` (`Fast` or `Careful`):

```text
  inputs: samples: List(Record(id: String, reads: File))
          mode:    Enum(Fast, Careful)

  samples ──> [ clean ] (each sample, when sample.id != "blank", on_failure: tolerate)
                 │  trimmed: List(Opt(File))
                 ▼
              [ check ] (each reads with drop_nulls: true,
                 │       match mode: Fast -> quick | Careful -> careful)
                 ▼
              outputs.reports: List(File)
```

Notice what happens to the **types** at each boundary:

1. `clean` loops over `samples` (`List(Record)`), guards with `when` (wrapping each item in `Opt`), and sets `on_failure: tolerate` (absorbing failed samples into `Null` instead of aborting the cohort). Its `trimmed` output therefore has type **`List(Opt(File))`**.
2. `check` scatters over `trimmed` with `drop_nulls: true`. Sophios statically narrows each element from `Opt(File)` to **`File`**, stripping skipped and failed samples automatically.
3. Inside `check`, `match` dispatches on `mode` (`Enum(Fast, Careful)`). Sophios statically proves that **every** enum member is handled and that both `quick` and `careful` return a compatible `report: File` output.

---

## Step 1: Define the workflow

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow
from sophios.api.python.types import (
    Enum,
    File,
    Inputs,
    List,
    Outputs,
    Record,
    String,
    symbol,
)


class Mode(Enum):
    Fast = symbol()
    Careful = symbol()


# Assume trim.wic, quick.wic, and careful.wic sit beside this script
trim = Tool.load("trim.wic")
quick = Tool.load("quick.wic")
careful = Tool.load("careful.wic")

wf_in = Inputs(
    samples=List(Record(id=String, reads=File)),
    mode=Mode(default=Mode.Careful),
)

clean = (
    Step("clean", trim, title="Trim reads", tolerate=True)
    .each(sample=wf_in.samples)
    .when(lambda s: s.id != "blank")
    .bind(
        reads=lambda s: s.reads,
        adapters=Path("data/adapters.fa"),
        min_quality=20,
    )
)

check = (
    Step.match("check", wf_in.mode, {Mode.Fast: quick, Mode.Careful: careful}, title="QC check")
    .each(reads=clean.outputs.trimmed, drop_nulls=True)
)

qc = Workflow(
    "cohort_qc",
    title="Cohort Read QC",
    inputs=wf_in,
    steps=[clean, check],
    outputs=Outputs(reports=check.outputs.report),
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
workflow: cohort_qc
title: Cohort Read QC
inputs:
  samples: 'List(Record(id: String, reads: File))'
  mode: Enum(Fast, Careful) = Careful
steps:
  clean:
    title: Trim reads
    run: trim
    each:
      sample: !* samples
    when: sample.id != "blank"
    on_failure: tolerate
    in:
      reads: !* sample.reads
      adapters: data/adapters.fa
      min_quality: 20
    out:
      trimmed: !& trimmed
  check:
    title: QC check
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

:::
::::

### Why the Python lambdas are NOT runtime callbacks

Look closely at `.when(lambda s: s.id != "blank")` and `.bind(reads=lambda s: s.reads)`. Sophios does **not** serialize Python bytecode or require Python inside your containers:

- When `Step.when()` or `Step.bind()` runs on your authoring machine, Sophios invokes your lambda **once** with a typed symbolic placeholder representing the loop item `sample`.
- `s.id != "blank"` records a pure, terminating Kernel predicate (`sample.id != "blank"`).
- `s.reads` records a typed field projection (`!* sample.reads`).
- Calling `qc.write_wic()` produces the exact `.wic` YAML shown in the second tab, and compiling to CWL or Nextflow emits pure, standalone target code.

:::{warning} Never use Python `if` on a symbolic handle
Writing `if s.id != "blank":` inside a Python workflow raises `E206` immediately, because `s.id` is a symbolic workflow value whose runtime value is unknown during graph construction. Always express runtime branching with `.when(...)`, `Step.match(...)`, or `Step.choose(...)`.
:::

---

## Step 2: Inspect the graph before running

Before committing to a long cluster job, visualize the checked workflow:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
drawing = qc.draw(label_edges=True)
drawing.render("cohort_qc", format="png")
```

In a Jupyter notebook, putting `qc.draw()` as the last expression in a cell displays the graph inline.

:::
:::{tab-item} .wic
:sync: wic

```bash
sophios --yaml cohort_qc.wic --graphviz --graph_label_edges
```

:::
::::

Visual cues in every Sophios drawing tell you the execution semantics at a glance:

- **Bold rounded box:** step loops (`each:`).
- **Dashed border:** step is conditional (`when:`) or tolerates failure (`on_failure: tolerate`) — its output is optional (`Opt`).
- **Double border:** nested subworkflow (when collapsed via `inline_depth`).
- **Blue arrows:** explicit dataflow edges; **dashed blue arrows:** ordering-only `after:` dependencies.

---

## Step 3: Deliberately break it — and watch static checking catch it

Try three common real-world mistakes and notice what Sophios tells you **before** any container launches:

### Mistake A: Forget `drop_nulls`

If you wire `clean.outputs.trimmed` (`List(Opt(File))`) into `check` without `drop_nulls=True`, `quick` and `careful` expect a `File`, not an `Opt(File)`. Sophios halts immediately at Stage 2 with **`E203` (`type_mismatch`)**, pointing directly at step `check`, port `reads`, and telling you the exact mismatch (`Opt(File)` vs. `File`).

### Mistake B: Add an enum case and forget to update `match`

Suppose a teammate adds `Deep = symbol()` to `Mode` (`Enum(Fast, Careful, Deep)`). Because `match` must be exhaustive, compilation halts with **`E205` (`non_exhaustive`)** naming the missing `Deep` arm.

### Mistake C: Pass a string key instead of an Enum member in Python

Writing `{ "Fast": quick, "Careful": careful }` instead of `{ Mode.Fast: quick, Mode.Careful: careful }` is refused with **`E205`** — match tables are always keyed by the matched type's own case objects (`Mode.Fast`, `types.Some`/`types.Null`, `types.File`/`types.Dir`, or `MySum.arm`), never raw strings.

To inspect the meaning and standard remediation of any diagnostic code at any time, run:

```bash
sophios --explain E205
```

---

## Step 4: Try runnable pairs from the Cookbook

Every concept in this walkthrough has a standalone runnable pair in `docs/cookbook/` that you can copy and execute immediately:

- `greet_many.py` / `greet_many.wic` — scattering three chained steps over a list of items.
- `greeting_if.py` / `greeting_if.wic` — conditional execution with `when`.
- `greeting_match.py` / `greeting_match.wic` — exhaustive `Enum` dispatch with `match`.
- `optional_file.py` / `optional_file.wic` — matching `Some` / `Null` on an `Opt(File)`.
- `docs/tutorials/test_rand_fail.wic` — tolerating partial failures in a loop with `on_failure: tolerate` + `drop_nulls: true`.

---

## Where to go next

- Want full mastery of file staging, companions (`.bam`/`.bai`), and writable output folders? Read [Files, Directories & Paths](../authoring/files-and-paths.md).
- Ready to compose existing `bio-cwl-tools` and `nf-core` modules in one workflow? Jump to [Mixing CWL & Nextflow Ecosystems](../authoring/mixing-ecosystems.md).
- Ready to run on Slurm or a remote workstation? See [Choosing a Remote Execution Mode](../execution/choosing-remote.md).
