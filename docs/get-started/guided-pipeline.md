# Guided Pipeline: A Real Multi-Sample Workflow

The [Quickstart](quickstart.md) ran three steps on a single file. Real lab analyses are messier:

- You have a **table of samples**, where each row holds a sample ID and a data file.
- Some rows are **blank controls** that should be skipped rather than analyzed.
- You want a **switch** (`Fast` for a quick look, `Careful` for publication runs) that picks which analysis tool runs.
- On a 200-sample cohort, **one bad or corrupt sample should not kill the other 199**.

This walkthrough builds a realistic multi-sample quality-control pipeline that handles all four needs cleanly — without writing fragile shell loops or ad-hoc error-handling scripts.

---

## What we are building

```text
  Inputs:
    samples  = list of { id: text, reads: file }
    mode     = Fast  or  Careful

  samples ──> [ clean ]  (run once per sample; skip if id == "blank"; tolerate failures)
                 │
                 │  gives back one optional file per sample (present or missing)
                 ▼
              [ check ]  (drop the skipped/failed samples; run `quick` if Fast, `careful` if Careful)
                 │
                 ▼
              reports    (list of final QC reports for every surviving sample)
```

Why this design works so well:

1. **Every sample runs independently** (`each`), so CWL (`Toil`) or Nextflow can fan them out in parallel across CPU cores or Slurm cluster nodes automatically.
2. **Skipping a blank (`when`) or tolerating a failure (`on_failure: tolerate`)** turns that sample's output into an *optional* result (`Opt(File)` — either a real file or missing).
3. **The next step (`check`) explicitly drops missing items (`drop_nulls: true`)**, so you can never accidentally hand a missing file to a tool that expects a real file.
4. **Choosing the tool (`match`)** checks at compile time that you handled **every** option in `mode` (`Fast` and `Careful`) and that both tools return the same kind of output.

---

## Step 1: Write the pipeline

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


# Define the allowed run modes as a closed choice (no typo-prone strings)
class Mode(Enum):
    Fast = symbol()
    Careful = symbol()


# Load your three tools (each can be a host-native .wic tool, containerized .wic, .cwl, or .nf)
trim = Tool.load("trim.wic")
quick = Tool.load("quick.wic")
careful = Tool.load("careful.wic")

# Declare what the workflow asks the user for at run time
wf_in = Inputs(
    samples=List(Record(id=String, reads=File)),
    mode=Mode(default=Mode.Careful),
)

# Step 1: Trim every non-blank sample; if one sample fails, keep going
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

# Step 2: Drop skipped/failed samples and run either `quick` or `careful`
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

### How those Python lambdas work (no Python needed on the cluster!)

If you read `.when(lambda s: s.id != "blank")` and wondered whether Sophios pickles Python code into your cluster jobs — it doesn't!

When Python builds `clean`, Sophios calls your lambda **once** right on your machine with a typed placeholder for `sample`. `s.id != "blank"` records the pure rule `sample.id != "blank"`, and `s.reads` records `!* sample.reads`. Calling `qc.write_wic()` produces the exact `.wic` YAML in the second tab, and compiling to CWL or Nextflow emits standalone target files with zero Python dependency at runtime.

:::{warning} Don't write Python `if` on a workflow value
Writing `if s.id != "blank":` inside a workflow raises **`E206`** immediately, because Sophios is building a plan before any data exists. Always express runtime decisions with `.when(...)`, `Step.match(...)`, or `Step.choose(...)`.
:::

---

## Step 2: Inspect the graph before running

Look at the workflow visually before running on a big cohort:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
drawing = qc.draw(label_edges=True)
drawing.render("cohort_qc", format="png")
```

In Jupyter, placing `qc.draw()` as the last line of a cell renders the diagram inline.

:::
:::{tab-item} .wic
:sync: wic

```bash
sophios --yaml cohort_qc.wic --graphviz --graph_label_edges
```

:::
::::

Every visual cue tells you how the step behaves:
- **Bold rounded box:** runs in a loop (`each`).
- **Dashed border:** conditional (`when`) or failure-tolerant (`on_failure: tolerate`) — may produce no output for some items.
- **Double border:** nested subworkflow (when collapsed via `inline_depth`).
- **Blue arrows:** explicit data connections; **dashed blue arrows:** ordering-only `after` dependencies.

---

## Step 3: See how Sophios catches real mistakes upfront

Here are three mistakes that routinely waste hours on a cluster — and how Sophios stops all three in under a second on your laptop:

1. **Forgetting `drop_nulls`:** Wire `clean.outputs.trimmed` (`List(Opt(File))`) into `check` without `drop_nulls=True`. Sophios stops with **`E203` (`type_mismatch`)**, pointing directly at `check.reads` because `quick` expects a real `File`, not a possibly missing `Opt(File)`.
2. **Adding a new mode and forgetting to wire it:** Add `Deep = symbol()` to `Mode` without adding a `Mode.Deep` branch to `Step.match`. Sophios stops with **`E205` (`non_exhaustive`)** naming the unhandled `Deep` case.
3. **Using a raw string key in Python `Step.match`:** Pass `{"Fast": quick}` instead of `{Mode.Fast: quick}`. Sophios refuses with **`E205`** so typos like `"Fsat"` can never slip past review.

Look up any diagnostic code at any time with:

```bash
sophios --explain E205
```

---

## Runnable examples to try right now

Every building block in this walkthrough has a ready-to-run `(.py, .wic)` pair in `docs/cookbook/`:

- `greet_many.py` / `greet_many.wic` — scattering three chained steps across a list.
- `greeting_if.py` / `greeting_if.wic` — conditional steps with `when`.
- `greeting_match.py` / `greeting_match.wic` — exhaustive `Enum` dispatch with `match`.
- `optional_file.py` / `optional_file.wic` — matching `Some` vs. `Null` on an optional file.
- `docs/tutorials/test_rand_fail.wic` — tolerating partial failures in a loop with `on_failure: tolerate` + `drop_nulls: true`.

---

## Where to go next

- **Want to wrap your own scripts or local tools (with or without Docker)?** Read [Writing Tools](../authoring/writing-tools.md).
- **Want to understand files, relative paths, staging, and `.bam`/`.bai` companions?** Read [Files, Directories & Paths](../authoring/files-and-paths.md).
- **Want to combine existing `bio-cwl-tools` and `nf-core` modules in one workflow?** Read [Mixing CWL & Nextflow Ecosystems](../authoring/mixing-ecosystems.md).
- **Ready to run on a remote workstation or Slurm cluster?** Read [Choosing a Remote Execution Mode](../execution/choosing-remote.md).
