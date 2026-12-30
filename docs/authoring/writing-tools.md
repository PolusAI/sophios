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
from sophios.api.python import Inputs, Outputs, Tool, stdout
from sophios.api.python.types import File

inputs = Inputs(text=File)
outputs = Outputs(counts=stdout("counts.txt"))

tally_local = Tool(
    "tally_words_local",
    inputs=inputs,
    outputs=outputs,
    command=["wc", "-w", inputs.text],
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

Export any Python `Tool` to a reusable `.wic` file, or emit a standalone CWL `CommandLineTool` or Nextflow DSL2 bundle directly through the back doors:

```python
from tally_words import tool

t = tool()
t.write("tally_words.wic")                # canonical 0.2.0 .wic tool
t.emit("cwl").write("dist/cwl")           # standalone tally_words.cwl
t.emit("nextflow").write("dist/nextflow") # standalone Nextflow DSL2 bundle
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

## Four execution bodies: `command`, `entrypoint`, `script`, `python` (`@task`)

Every tool declares **exactly one** execution body (`E102` if none or more than one):

| Body | When to use it | Host vs. container behavior |
|---|---|---|
| **`command`** | Standard CLI invocations naming the executable explicitly (`['samtools', 'sort', ...]`). **Preferred** for portability. | On host: runs the command directly. In a container: overrides the image's `ENTRYPOINT` so `command` runs cleanly on both CWL and Nextflow. |
| **`entrypoint`** | Container images whose `ENTRYPOINT` *is* the program and expects only arguments (common in PolusAI / BioContainers plugins). | Preserves the image's `ENTRYPOINT` and passes your argument words on both CWL and Nextflow. |
| **`script`** | Multi-line Bash, Python, R, or Perl scripts (`bash -euo pipefail` by default, or any custom `interp`). | Executes the script body in the task working directory (on host or inside `container`) with `{port}` interpolation. |
| **`python` / `@task`** | Typed top-level Python functions (`@task` or `Tool(..., python="pkg.mod.fn")` in Python, `python: pkg.mod.fn` in `.wic`) lowered portably to CWL and Nextflow. | On host: local runs (`Workflow.run` and `sophios run`) bind each task to the current Python interpreter and its resolved module root (or fail pre-flight with `E401` if unimportable) without altering the runner's environment; `sophios compile` stays portable (`python3`). In a container: use `Tool(..., python="pkg.mod.fn", container=...)` (or `.wic` `python:`) so the container only needs plain Python + your package with zero `sophios` install; `@task` inside a container also needs `sophios` installed because the module imports `@task`. |

### Typed Python functions (`@task` / `python:`)

Decorate any synchronous top-level Python function with `@task` to turn it into a portable `Tool` that remains directly callable in Python. Annotate file/directory paths with `types.File`/`types.Dir` (or `Annotated[Path, types.File]`); multi-arm unions, positional-only parameters, and `async def` are refused at decoration time (`E102`), and dotfile output basenames are refused at run time:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from pathlib import Path
from typing import Annotated
from sophios.api.python import task
from sophios.api.python.types import File

type FilePath = Annotated[Path, File]

@task
def scale_value(src: FilePath, factor: float = 2.0) -> float:
    return float(src.read_text(encoding="utf-8").strip()) * factor
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
tool: scale_value
inputs:
  src: File
  factor: Float = 2.0
outputs:
  result: Float
python: my_pkg.tasks.scale_value
```

:::
::::

### Inline script with custom interpreter (Python, R, Bash, …)

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Inputs, Outputs, Tool, path
from sophios.api.python.types import File, Float

inputs = Inputs(table=File, scale=Float(default=1.0))
outputs = Outputs(scaled=path("scaled.tsv"))

normalize = Tool(
    "normalize",
    inputs=inputs,
    outputs=outputs,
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
| Runtime resources | `Runtime.cores`, `Runtime.memory` | `{runtime.cores}`, `{runtime.memory}` | Allocated core count / RAM MiB |

`.opt(...)` and `.repeat(...)` follow the exact same positional-lambda rule as `Step.bind(...)`: passing a plain prefix appends the value automatically, while passing a lambda places or projects the item (`f.basename`, `f.nameroot`, `f.nameext`, or a `Record` field) yourself.

---

## Capturing outputs

Every tool output declares both its **type** and its **capture source** (`stdout`, `stderr`, `path`, `glob`, `read` directly inside `Outputs(...)` in Python; `Type = source` in `.wic`). All captures accept input port handles (for example `path(inputs.reads.nameroot, ".bam")` or `path(inputs.out_dir, Dir)`), and `path(...)`/`read("<file>")` output ports can be passed straight into `command`, `args`, or `env` as sink handles (`out.masks`) so the path is written once:

| Capture source | Python (`sophios.api.python`) | `.wic` | Meaning |
|---|---|---|---|
| Standard output file | `stdout("counts.txt")` or bare `stdout` | `File = stdout` + `stdout: counts.txt` | Captures `stdout` as `File` (optionally pass a `File(...)` type) |
| Standard error file | `stderr("err.log")` or bare `stderr` | `File = stderr` + `stderr: err.log` | Captures `stderr` as `File` |
| Exact path | `path("out/summary.txt")` / `path("masks", Dir)` | `File = path("out/summary.txt")` | Exact relative `File` (default) or `Dir` inside the workdir |
| Glob match | `glob("*.tsv", List(File))` | `List(File) = glob("*.tsv")` | Matches sorted deterministically in Unicode code-point order; type is always explicit |
| Value read | `read(stdout)` / `read("scores.json", Map(Float))` | `<Type> = read(stdout)` | Reads UTF-8 text (<= 64 KiB) from `stdout`, `stderr`, or a relative file into `String` (raw) or any non-path type (strict JSON) |

:::{admonition} Cardinality rules on `glob`
:class: important

- `File = glob("*.bam")` requires **exactly one** match; zero or multiple matches fail the step at runtime.
- `Opt(File) = glob("*.bam")` yields `Null` on zero matches and `Some(file)` on one match.
- `List(File) = glob("*.bam")` collects zero or more matches sorted by code-point order.
:::

---

## Resources, GPUs, environment, and staging

Declare hardware/scheduler needs with `needs:` (`Needs(...)`), environment variables at top-level `env:`, and workdir file staging with `stage:` (`Stage`, `StageText`, `StageData` — where `StageData(port, as_path=...)` / `stage: [{data: port, as: ...}]` stages pure-data inputs as raw UTF-8 for `String` or canonical JSON otherwise, rejecting `File`/`Dir`):

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Inputs, Needs, Outputs, Stage, Tool, path
from sophios.api.python.types import Dir, File

inputs = Inputs(model=File, images=Dir)
outputs = Outputs(masks=path("masks", Dir))

infer = Tool(
    "segment_cells",
    inputs=inputs,
    outputs=outputs,
    container="ghcr.io/polusai/cell-seg:2.1",
    needs=Needs(
        cores=4,
        memory="16 GiB",
        disk="40 GiB",
        gpus=1,
        time="2 h",
        network=False,
        gpu_runtime="12.6",
        gpu_capability="8.0",
    ),
    env={"OMP_NUM_THREADS": "4", "MODEL_NAME": inputs.model.basename},
    stage=[Stage(inputs.model, as_path="weights.pt")],
    command=[
        "segment",
        "--weights", "weights.pt",
        "--in", inputs.images,
        "--out", "masks",
    ],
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
| `network` | `NetworkAccess.networkAccess` | Emits an informational `E303` note (no per-process network isolation) |

### Task secrets (`secrets:`)

Declare credential environment-variable names on any `Tool` or `@task` via `secrets=["API_TOKEN"]` (or `secrets: [API_TOKEN]` in `.wic`). Secret values are never stored in workflow files, job inputs, `run.sh`, `job.sh`, logs, or provenance archives:

- **`cwltool`:** Lowers to `cwltool:Secrets` hints and `EnvVarRequirement` with `--enable-ext`; values are piped directly from the environment into runner stdin (`-`) with no temporary secret files on disk, and `cwltool` masks them in logs and `--provenance`.
- **`Toil`:** Lowers to `cwltool:Secrets` piped over stdin (`-`), **but a failed local Toil run leaves secret values in plain text on disk** inside `jobStore_<workflow>/` (`shared/environment.pickle` and job files) because local Toil defaults to `--clean onSuccess`. Pass `Toil("--clean", "always")` when failed runs must not retain `jobStore_<workflow>/` on disk.
- **Nextflow:** Lowers to native `secret '<NAME>'` process directives backed by Nextflow's secret store (`nextflow secrets set <NAME> <value>`).
- **Compute service:** Refuses workflows declaring `secrets` (`cmp001`); run locally or on a site (`Machine`/`Slurm`).

:::{admonition} When do you still need raw CWL?
:class: tip

If a tool genuinely requires inline JavaScript (`$(...)`), custom `outputEval`, or specialized CWL extensions that `.wic` cannot express, write a standard CWL v1.2 `CommandLineTool` file (or pass a `cwl_utils` `CommandLineTool` / mapping) and load it via `Tool.load(...)`.
:::
