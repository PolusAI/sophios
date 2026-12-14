# Quickstart

In five minutes you will do the two fundamental things Sophios is built for:

1. **Wrap an everyday command into a reproducible tool (program)** — running directly on your machine with **no container required** (and see how adding one line makes it containerized if you want).
2. **Wire three tools into a workflow**, check it before running, draw a diagram of it, execute it, and see where every output file lands.

No workflow-engine background is assumed — every line is explained in plain English.

---

## Part 1: Turn one command into a reproducible tool (no Docker needed)

Suppose you regularly run `wc -w notes.txt > counts.txt` to count the words in a text file. By itself, a terminal command has no declared inputs, no declared outputs, and no check that the file exists before you run it.

Here is that exact command as a self-contained Sophios **tool**. Notice there is **no `container`** field — it runs your machine's own `wc` directly:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from pathlib import Path
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout
from sophios.api.python.types import File

# 1. Declare inputs and outputs, then wire the command (no container needed — runs host `wc`)
inputs = Inputs(text=File)
outputs = Outputs(counts=stdout("counts.txt"))

count_words = Tool(
    "count_words",
    inputs=inputs,
    outputs=outputs,
    command=["wc", "-w", inputs.text],
)

# Optional: save as a shareable .wic tool (or emit standalone .cwl / .nf via count_words.emit("cwl").write("dist"))
count_words.write("count_words.wic")

# 2. Wrap it in a one-step workflow and run it on a local file
Path("notes.txt").write_text("Hello from a host-native Sophios tool\n", encoding="utf-8")
step = Step("count", count_words).bind(text=Path("notes.txt"))
result = Workflow("run_count", steps=[step]).run()
print("Saved output to:", result.outdir)
```

:::
:::{tab-item} .wic
:sync: wic

Save the tool itself as `count_words.wic`:

```yaml
tool: count_words
inputs:
  text: File
outputs:
  counts: File = stdout
command: wc -w {text}
stdout: counts.txt
```

And a tiny one-step workflow (`run_count.wic`) that runs it on `notes.txt`:

```yaml
workflow: run_count
steps:
  count:
    run: count_words
    in:
      text: notes.txt
    out:
      counts: !& counts
outputs:
  counts: !* counts
```

Create `notes.txt` and run it directly on your machine:

```bash
echo "Hello from a host-native Sophios tool" > notes.txt
sophios --yaml run_count.wic --run_local --quiet
```

:::
::::

### Want that exact tool to run inside a container instead?

Add **one line** — `container='debian:bookworm-slim'` in Python or `container: debian:bookworm-slim` in `.wic` — and nothing else changes. Sophios will automatically pull the image and run `wc` inside Docker, Podman, or Singularity. Mix host-native tools and containerized tools freely in the same workflow.

---

## Part 2: Wire three tools into a workflow

Now let's chain three steps where each step feeds its output into the next:

```text
  [ touch ] ──(empty_file)──> [ append ] ──(greeting_file)──> [ cat ] ──> message
  filename="greeting.txt"     str="Hello, Sophios"                        greeting
```

1. **`touch`** creates an empty file named `greeting.txt`.
2. **`append`** writes `"Hello, Sophios"` into that file and produces the updated file.
3. **`cat`** reads the file and returns its contents as text (`message`).

These exact paired files already live in `docs/cookbook/` inside your `sophios` clone:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greeting.py
:language: python
:caption: docs/cookbook/greeting.py
```

Reading it line by line:

- **`Tool.load(...)`** reads any tool file — `.wic`, `.cwl`, or `.nf#PROCESS` — and checks its input/output names immediately.
- **`Step("append", ...).bind(...)`** creates a step and plugs values into its inputs. Passing `touch.outputs.file` connects `touch`'s output directly to `append`'s input. Misspell a port name or pass the wrong kind of value, and Python tells you immediately on that line.
- **`Workflow("greeting", steps=[...], outputs=...)`** assembles the pipeline and checks the entire graph before anything runs.

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greeting.wic
:language: yaml
:caption: docs/cookbook/greeting.wic
```

Reading it line by line:

- **`workflow: greeting`** names this workflow.
- **`run: std/touch`** names which tool the step runs (built-in `std/` tools, tools beside the file, or paths configured in `sophios.toml`).
- **`!& empty_file`** gives a name to a step's output (think of `&` as *"save under this name"*).
- **`!* empty_file`** plugs that saved output into a later step's input (think of `*` as *"use that saved value here"*).
- **`outputs:`** chooses which results the workflow hands back when it finishes.

:::
::::

Python and `.wic` are two spellings of the **exact same workflow**: calling `workflow().write()` produces the `.wic` file, and `Workflow.from_wic("greeting.wic")` loads it back into Python.

---

## Part 3: Check, draw, and run

### 1. Check for mistakes before running

Before pulling images or starting any job, check the workflow and your machine:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from greeting import workflow

workflow().check()
```

:::
:::{tab-item} .wic
:sync: wic

```bash
cd sophios/docs/cookbook
sophios --yaml greeting.wic --check
```

:::
::::

```text
Checked greeting: nothing in the way of a local run on this machine. Nothing was written, pulled or run.
```

Try introducing a deliberate typo — change `filename: greeting.txt` to `file_name: greeting.txt` and run `--check` again. Sophios stops immediately with **`E203`**, tells you the exact line and port name that doesn't exist, and lists the valid input ports.

### 2. Draw a picture of the workflow

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from greeting import workflow

# Displays inline in Jupyter, or save to PNG with .render("greeting", format="png")
workflow().draw(label_edges=True)
```

:::
:::{tab-item} .wic
:sync: wic

```bash
sophios --yaml greeting.wic --graphviz --graph_label_edges
```

:::
::::

### 3. Execute it locally

::::{tab-set}
:::{tab-item} Python
:sync: python

```bash
python greeting.py
```

Or inspect the returned `RunResult` directly:

```python
from greeting import workflow

result = workflow().run()
print("Message:", result.outputs["message"].strip())
print("Output folder:", result.outdir)
```

:::
:::{tab-item} .wic
:sync: wic

```bash
sophios --yaml greeting.wic --run_local
```

:::
::::

### What Sophios just did

Every local run executes four predictable stages:

```text
  [1. Compile]       ──>  [2. Pre-flight]     ──>  [3. Prepare images]  ──>  [4. Run]
  Verify all types        Check input paths,       Pull images ONLY if       Run cwltool, Toil,
  and emit CWL / NF       folders & runner         a tool names container    or Nextflow; save
  into autogenerated/     availability             (skipped for host tools)  outputs & summary JSON
```

When it finishes:
- `greeting.txt` is inside the timestamped folder printed on the last line (`autogenerated/outdir_cwltool_greeting_<time>/`).
- `autogenerated/output_greeting.json` holds every output value in structured JSON.
- `autogenerated/greeting.cwl` is plain, standalone CWL v1.2 that runs directly with `cwltool` even without Sophios installed.

---

## Part 4: Run the exact same workflow on Nextflow

Switch only the `target` flag to compile and run any portable workflow (such as `scatter` from the cookbook) as a standalone Nextflow DSL2 pipeline:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from scatter import workflow

cwl_res = workflow().run(target="cwl")
nf_res = workflow().run(target="nextflow")
```

:::
:::{tab-item} .wic
:sync: wic

```bash
sophios --yaml scatter.wic --run_local
sophios --yaml scatter.wic --target nextflow --run_local
```

:::
::::

---

## Next step

Ready to handle real lab cohorts — lists of samples, skipping blanks, switching tools by setting, and surviving individual sample failures? Continue to the [Guided Pipeline](guided-pipeline.md).
