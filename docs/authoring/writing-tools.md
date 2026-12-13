# Writing Tools

When a program does not yet have a `.cwl` or `.nf` wrapper — or when you want a single portable tool definition that compiles cleanly to **both** CWL v1.2 and Nextflow DSL2 — describe it directly as a 0.2.0 `Tool` in Python or a `tool:` `.wic` file.

---

## A minimal portable tool

This tool runs `wc -w` on an input file inside `debian:bookworm-slim` and captures standard output into `counts.txt`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/tally_words.py
:language: python
:caption: docs/cookbook/tally_words.py
```

Write it out as a standalone `.wic` tool file any workflow can reuse:

```python
from pathlib import Path
from tally_words import tool

Path("tally_words.wic").write_text(tool().write_wic(), encoding="utf-8")
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/tally_words.wic
:language: yaml
:caption: docs/cookbook/tally_words.wic
```

:::
::::

A `Tool` built in Python can be passed straight into `Step("count", tool())` with no intermediate file, or saved as a `.wic` file beside your workflows (`run: tally_words`).

---

## Three execution bodies: `command`, `entrypoint`, `script`

Every tool declares **exactly one** execution body (`E102` if none or more than one):

| Body | When to use it | Container behavior |
|---|---|---|
| **`command`** | Standard CLI invocations where you name the executable explicitly (`['samtools', 'sort', ...]`). **Preferred** for portability. | Overrides the container's `ENTRYPOINT` (`--entrypoint ''` on Docker/Nextflow; `baseCommand` on CWL). Runs identically on host if `container` is omitted. |
| **`entrypoint`** | Container images whose `ENTRYPOINT` *is* the program and expects only arguments (common in PolusAI / BioContainers plugins). | Preserves the image's `ENTRYPOINT` and passes your argument words to it on both CWL and Nextflow. |
| **`script`** | Multi-line shell or interpreter scripts (Bash by default with `bash -euo pipefail`, or custom `interp` like `python3`). | Executes the script body in the task working directory with `{port}` interpolation. |

### Script example with custom interpreter

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Tool, types

inp = types.Inputs(table=types.File, scale=types.Float(default=1.0))
normalize = Tool(
    "normalize",
    inputs=inp,
    outputs=types.Outputs(scaled=types.Output(types.File, types.path("scaled.tsv"))),
    container="python:3.12-slim",
    interp=["python3", "-u"],
    script=(
        "import pathlib\n"
        "text = pathlib.Path('{table}').read_text()\n"
        "pathlib.Path('scaled.tsv').write_text(text)\n"
    ),
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
tool: normalize
container: python:3.12-slim
inputs:
  table: File
  scale: Float = 1.0
script:
  interp: [python3, -u]
  body: |
    import pathlib
    text = pathlib.Path('{table}').read_text()
    pathlib.Path('scaled.tsv').write_text(text)
outputs:
  scaled: File = path("scaled.tsv")
```

:::
::::

---

## Building command lines safely (`flag`, `opt`, `repeat`)

CLI tools frequently have boolean flags, optional `--key value` arguments, and repeated `--tag A --tag B` arguments. Instead of assembling shell strings (which breaks quoting and forces engine-specific JavaScript/Groovy), Sophios provides structured argv combinators that preserve exact argument boundaries on both CWL and Nextflow:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/tool_words.py
:language: python
:caption: docs/cookbook/tool_words.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/tool_words.wic
:language: yaml
:caption: docs/cookbook/tool_words.wic
```

:::
::::

### Combinator reference

| Input type | Python combinator | `.wic` syntax | Emitted argv |
|---|---|---|---|
| `Bool` / `Opt(Bool)` | `inp.quiet.flag("--quiet")` | `{quiet: --quiet}` | `--quiet` iff `true` / `Some(true)` |
| `Opt(T)` | `inp.label.opt("--label")` | `{label: --label {label}}` | `--label <val>` iff `Some(val)` |
| `Opt(File)` (custom) | `inp.ref.opt(lambda f: ["--ref", f.basename])` | `{ref: --ref {ref.basename}}` | `--ref <basename>` iff present |
| `List(T)` | `inp.tags.repeat("--tag")` | `{tags: --tag {tags}}` | `--tag A --tag B ...` once per item |
| `List(File)` (custom) | `inp.files.repeat(lambda f: f.basename)` | `{files: {files.basename}}` | One projected word per item |
| Runtime resources | `types.Runtime.cores`, `types.Runtime.memory` | `{runtime.cores}`, `{runtime.memory}` | Allocated core count / RAM MiB |

Notice how `.opt(...)` and `.repeat(...)` follow the exact same rule as `Step.bind(...)`: passing a plain prefix appends the item automatically, while passing a lambda places or projects the item (such as `f.basename`, `f.nameroot`, `f.nameext`, or a `Record` field) yourself.

---

## Capturing outputs

Every tool output declares both its **type** and its **capture source** (`Output(type, source)` in Python; `Type = source` in `.wic`):

| Capture source | Python | `.wic` | Meaning |
|---|---|---|---|
| Standard output file | `Output(File, types.stdout)` | `File = stdout` | Captures `stdout` (name the file with `stdout: out.txt`) |
| Standard error file | `Output(File, types.stderr)` | `File = stderr` | Captures `stderr` (name the file with `stderr: err.log`) |
| Exact path | `Output(File, types.path("out/summary.txt"))` | `File = path("out/summary.txt")` | Exact relative file or `Dir` inside the workdir |
| Glob match | `Output(List(File), types.glob("*.tsv"))` | `List(File) = glob("*.tsv")` | Matches sorted deterministically in Unicode code-point order |
| Text read | `Output(String, types.text(types.stdout))` | `String = text(stdout)` | Reads UTF-8 text from `stdout`, `stderr`, or a relative file path into a `String`, `Int`, `Float`, or `Bool` |

:::{important} Cardinality rules on `glob`
- `File = glob("*.bam")` requires **exactly one** match; zero or multiple matches fail the step at runtime.
- `Opt(File) = glob("*.bam")` yields `Null` on zero matches and `Some(file)` on one match.
- `List(File) = glob("*.bam")` collects zero or more matches sorted by code-point order.
:::

---

## Resources, GPUs, environment, and staging

Declare hardware/scheduler needs with `needs:` (`types.Needs(...)`), environment variables at top-level `env:`, and workdir file staging with `stage:` (`types.Stage`, `types.StageText`):

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Tool, types

inp = types.Inputs(model=types.File, images=types.Dir)
infer = Tool(
    "segment_cells",
    inputs=inp,
    outputs=types.Outputs(masks=types.Output(types.Dir, types.path("masks"))),
    container="ghcr.io/polusai/cell-seg:2.1",
    needs=types.Needs(
        cores=4,
        memory="16 GiB",
        disk="40 GiB",
        gpus=1,
        time="2 h",
        network=False,
        gpu_runtime="12.6",
        gpu_capability="8.0",
    ),
    env={"OMP_NUM_THREADS": "4", "MODEL_NAME": inp.model.basename},
    stage=[types.Stage(inp.model, as_path="weights.pt")],
    command=["segment", "--weights", "weights.pt", "--in", inp.images, "--out", "masks"],
    labels=[types.Labels.gpu],
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
tool: segment_cells
container: ghcr.io/polusai/cell-seg:2.1
needs:
  cores: 4
  memory: 16 GiB
  disk: 40 GiB
  gpus: 1
  time: 2 h
  network: false
  gpu_runtime: "12.6"
  gpu_capability: "8.0"
env:
  OMP_NUM_THREADS: "4"
  MODEL_NAME: "{model.basename}"
labels: [gpu]
inputs:
  model: File
  images: Dir
stage:
  - input: model
    as: weights.pt
command: segment --weights weights.pt --in {images} --out masks
outputs:
  masks: Dir = path("masks")
```

:::
::::

### How `Needs` lowers across targets

| Field | CWL v1.2 | Nextflow DSL2 |
|---|---|---|
| `cores` | `ResourceRequirement.coresMin` | `cpus <n>` |
| `memory` | `ResourceRequirement.ramMin` (MiB) | `memory "<mb> MB"` |
| `disk` | `ResourceRequirement.outdirMin` / `tmpdirMin` | Handled by executor / workdir |
| `time` | `ToolTimeLimit.timelimit` (seconds) | `time "<sec> s"` |
| `gpus` | `cwltool:CUDARequirement.cudaDeviceCountMin` | `accelerator <n>` + `--gpus all` (Docker) or `--nv` (Singularity) |
| `gpu_runtime`, `gpu_capability` | `cudaVersionMin`, `cudaComputeCapability` | Emits an informational `E303` note and still requests `gpus` |
| `network` | `NetworkAccess.networkAccess` | Native container networking |

:::{tip} When do you still need raw CWL?
If a tool genuinely requires inline JavaScript (`$(...)`), custom `outputEval`, or specialized CWL extensions that `.wic` cannot express, use the quarantined CWL builder in `sophios.api.python.legacy.CommandLineTool` and bridge it via `Tool.from_clt(clt)`. See [CWL Escape Hatch](../reference/cwl-escape-hatch.md).
:::
