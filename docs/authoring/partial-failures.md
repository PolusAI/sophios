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
    message=fail.outputs.failout,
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

To tolerate other expected domain exit codes (for example exit code `2` or `3` meaning "insufficient reads"), pass an explicit list of positive exit codes:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
align = Step("align", align_tool, tolerate=[2, 3]).each(sample=wf_in.samples)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
align:
  run: align_tool
  on_failure:
    tolerate: [2, 3]
  each:
    sample: !* samples
```

:::
::::

Exit codes `2` and `3` produce `Null`; exit code `137` still aborts the run so an out-of-memory bug is never silently swallowed.

---

## Target behavior & current boundaries

On **both** CWL and Nextflow, `on_failure: tolerate` is supported on direct calls to portable `ExecTask` and `ScriptTask` tools (`src/sophios/doors/protocols.py`). Applying `tolerate` to a whole subworkflow or an opaque foreign task refuses at compile time with **`E303`** — place `tolerate` on the failing tool step *inside* the subworkflow instead.

| Target | How it lowers | Notes |
|---|---|---|
| **CWL (`cwltool` / `Toil`)** | Emits `successCodes: [0, <codes>]` on the tool plus an exit-code check step returning `Opt` | Combines freely with `each:` and `when:`. |
| **Nextflow (`nextflow`)** | Captures the task exit status and wraps tolerated exits as `Null` in the typed `Opt` channel | Combines freely with `each:` and `when:`. |
