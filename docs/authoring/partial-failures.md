# Partial Failures (`on_failure: tolerate`)

When a workflow fans out across 500 samples and sample #317 has corrupt input or hits a convergence failure, the default behavior of every workflow engine is to abort the entire run and discard or stall the other 499 results.

Sophios makes partial-failure handling **explicit and type-safe** through `on_failure: tolerate` (in Python, `tolerate=True` or `tolerate=[codes]`).

---

## How `tolerate` works

Marking a step with `tolerate` changes both its runtime behavior and its **static type**:

```text
  WITHOUT tolerate:
    step output type:  Record(bam: File)           (inside each: List(File))
    non-zero exit:     aborts the workflow (E501)

  WITH tolerate:
    step output type:  Opt(Record(bam: File))  (in each: List(Opt(File)))
    tolerated exit:    step yields Null; remaining items continue uninterrupted
    untolerated exit:  still aborts the workflow immediately
```

Because the output becomes `Opt(...)`, the type checker **forces** every downstream consumer to acknowledge that an item might be missing — either by:

1. Passing **`drop_nulls=True`** (`drop_nulls: true`) on a downstream `.each(...)` loop to skip failed items and narrow `Opt(T)` back to `T`, or
2. Using **`match`** on `Some` / `Null` to run a fallback step for failed items.

You can never accidentally pass a failed sample's missing file to a downstream tool that expects a real `File`.

---

## Example: tolerating failing items in a loop

This workflow generates a list of failure probabilities, runs a tool that intentionally fails with each probability under `tolerate`, and echoes only the items that succeeded:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from pathlib import Path

from sophios.api.python import Inputs, Step, Tool, Workflow
from sophios.api.python.types import Float, List

TUTORIALS = Path("docs/tutorials")

wf_in = Inputs(
    probabilities=List(Float)(
        default=[0.9, 0.91, 0.92, 0.93, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99, 1.0]
    )
)
fail = Step("fail", Tool.load(TUTORIALS / "fail.wic"), tolerate=True).each(
    with_probability=wf_in.probabilities
)
echo = Step("echo", Tool.load("std/echo")).each(
    message=fail.failout,
    drop_nulls=True,
)
flow = Workflow("test_rand_fail", inputs=wf_in, steps=[fail, echo])
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../tutorials/test_rand_fail.wic
:language: yaml
:caption: docs/tutorials/test_rand_fail.wic
```

:::
::::

---

## Restricting or expanding tolerated exit codes

Passing `tolerate=True` (`on_failure: tolerate`) tolerates **exit code `1` only** — infrastructure failures like `127` (missing executable) or `137` (OOM-kill) still abort the run immediately so real environment bugs are never silently swallowed.

To tolerate other expected domain exit codes, pass integers, inclusive range strings (`"1-125"`), lists mixing both (`[1, "2-10"]`), or `"any"` (every non-zero exit code `1..255`):

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
align = Step("align", align_tool, tolerate="1-125").each(sample=wf_in.samples)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
align:
  run: align_tool
  on_failure:
    tolerate: "1-125"
  each:
    sample: !* samples
```

:::
::::

Exit codes `1..125` produce `Null`; exit code `137` still aborts the run so an out-of-memory bug is never silently swallowed.

---

## Keeping independent branches running (`--keep-going`)

`on_failure: tolerate` handles expected per-step failures in the type system. For *unexpected* failures, pass `--keep-going` on `sophios run` (or `keep_going=True` on `Cwltool`, `Toil`, or `Nextflow`) so independent branches still finish before the run exits non-zero (`cwltool --on-error continue`, `toil-cwl-runner --stopOnFirstFailure false`, Nextflow `process.errorStrategy = 'ignore'` + `workflow.failOnIgnore = true`, composing with `RunPolicy(retries=...)`).

---

## Target behavior & current boundaries

On **both** CWL and Nextflow, `on_failure: tolerate` is supported on direct calls to portable `ExecTask`, `ScriptTask`, and `CodeTask` tools, and on **portable subworkflows** (lowered before both doors via an Option-monad short-circuiting pass so a failed inner step skips downstream inner steps and yields `Null`). Applying `tolerate` to an opaque foreign task or a subworkflow with an un-tolerated inner `each:` refuses at compile time with **`E303`**. On CWL, a tolerated step or subworkflow step with zero outputs (`Opt(Record())`), or a tolerated subworkflow whose output is already optional (for example from an inner `when:` or an inner `tolerate`, yielding `Opt(Opt(T))`), is also refused with `E303` because CWL cannot represent those Option types injectively (Nextflow accepts both).

| Target | How it lowers | Tolerated failures summary |
|---|---|---|
| **CWL (`cwltool`)** | Emits `successCodes: [0, <codes>]` on the tool plus an exit-code check step returning `Opt` | Prints `Tolerated failures (N):` with real step names (`step` / `sub~step`) to `stderr`. |
| **CWL (`Toil`)** | Same CWL lowering | Not printed (Toil runs outside `cwltool_main`). |
| **Nextflow (`nextflow`)** | Captures the task exit status and wraps tolerated exits as `Null` in the typed `Opt` channel | Prints `Tolerated failures (N):` with real step names (`step` / `sub~step`) to `stderr`. |
