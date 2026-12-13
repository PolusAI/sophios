# Writing Tools (Reproducible Programs)

A Sophios **tool** (`Tool` in Python, `tool:` in `.wic`) turns any command-line program or script into a **standalone, typed, reproducible unit** that you can share, test, reuse across projects, and compile cleanly to **both** CWL v1.2 and Nextflow DSL2.

**Containerization is completely optional.** Omit `container` to run host binaries, Conda-installed tools, or local Python/R/Bash scripts directly on your machine. Add `container` whenever you want a pinned Docker, Podman, or Singularity image. Both host-native and containerized tools behave identically inside workflows and can be mixed freely.

---

## Host-native vs. containerized tools

Start with the exact same `wc -w` word counter written both ways:

### Host-native tool (no container required)

Runs `wc` directly from the execution machine's `PATH` (ideal for local scripts, Conda environments, and fast iteration):

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Tool, types

inputs = types.Inputs(text=types.File)
tally_local = Tool(
    "tally_words_local",
    inputs=inputs,
    outputs=types.Outputs(counts=types.Output(types.File, types.stdout)),
    command=["wc", "-w", inputs.text],
    stdout="counts.txt",
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
tool: tally_words_local
inputs:
  text: File
outputs:
  counts: File = stdout
command: wc -w {text}
stdout: counts.txt
```

:::
::::

### Containerized tool (portable across laptops & HPC)

Add `container:` to pin the exact OS/binary environment (verified pair from `docs/cookbook/`):

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/tally_words.py
:language: python
:caption: docs/cookbook/tally_words.py
```

Export any Python `Tool` to a reusable `.wic` file at any time:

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

A `Tool` built in Python goes straight into `Step("count", tool())` with no extra file, or saves cleanly as `<name>.wic` so `.wic` workflows can call it with `run: tally_words`.

---

## Three execution bodies: `command`, `entrypoint`, `script`

Every tool declares **exactly one** execution body (`E102` if none or more than one):

| Body | When to use it | Host vs. container behavior |
|---|---|---|
| **`command`** | Standard CLI invocations naming the executable explicitly (`['samtools', 'sort', ...]`). **Preferred** for portability. | On host: runs the command directly. In a container: overrides the image's `ENTRYPOINT` so `command` runs cleanly on both CWL and Nextflow. |
| **`entrypoint`** | Container images whose `ENTRYPOINT` *is* the program and expects only arguments (common in PolusAI / BioContainers plugins). | Preserves the image's `ENTRYPOINT` and passes your argument words on both CWL and Nextflow. |
| **`script`** | Multi-line Bash, Python, R, or Perl scripts (`bash -euo pipefail` by default, or any custom `interp`). | Executes the script body in the task working directory (on host or inside `container`) with `{port}` interpolation. |

### Inline script with custom interpreter (Python, R, Bash, …)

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
    # Omit `container=` to use your active Conda Python, or pin an image:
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
container: python:3.12-slim   # optional: omit to run local python3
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

CLI tools frequently accept boolean switches, optional `--key value` arguments, and repeated `--tag A --tag B` arguments. Instead of fragile shell string concatenation (which breaks quoting and forces engine-specific JavaScript or Groovy), Sophios gives you structured argv combinators that preserve exact argument boundaries on both CWL and Nextflow:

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

`.opt(...)` and `.repeat(...)` follow the exact same positional-lambda rule as `Step.bind(...)`: passing a plain prefix appends the value automatically, while passing a lambda places or projects the item (`f.basename`, `f.nameroot`, `f.nameext`, or a `Record` field) yourself.

---

## Capturing outputs

Every tool output declares both its **type** and its **capture source** (`Output(type, source)` in Python; `Type = source` in `.wic`):

| Capture source | Python | `.wic` | Meaning |
|---|---|---|---|
| Standard output file | `Output(File, types.stdout)` | `File = stdout` | Captures `stdout` (name the file with `stdout: out.txt`) |
| Standard error file | `Output(File, types.stderr)` | `File = stderr` | Captures `stderr` (name the file with `stderr: err.log`) |
| Exact path | `Output(File, types.path("out/summary.txt"))` | `File = path("out/summary.txt")` | Exact relative file or `Dir` inside the workdir |
| Glob match | `Output(List(File), types.glob("*.tsv"))` | `List(File) = glob("*.tsv")` | Matches sorted deterministically in Unicode code-point order |
| Text read | `Output(String, types.text(types.stdout))` | `String = text(stdout)` | Reads UTF-8 text from `stdout`, `stderr`, or a relative file path into a `String` output (`E203` for non-`String` types) |

:::{admonition} Cardinality rules on `glob`
:class: important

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

:::{admonition} When do you still need raw CWL?
:class: tip

If a tool genuinely requires inline JavaScript (`$(...)`), custom `outputEval`, or specialized CWL extensions that `.wic` cannot express, use the quarantined CWL builder in `sophios.api.python.legacy.CommandLineTool` and bridge it via `Tool.from_clt(clt)`. See [CWL Escape Hatch](../reference/cwl-escape-hatch.md).
:::
