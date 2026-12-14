# Sophios

[![doc-build-status](https://readthedocs.org/projects/sophios/badge/?version=latest)](https://sophios.readthedocs.io/en/latest/)

**Sophios** is a statically checked compiler and runner for reproducible tools (`Tool`) and workflows (`Workflow`). Write them in Python or `.wic` YAML, compose existing CWL and Nextflow tools and workflows (including `nf-core`), verify every port and file type before anything executes, and compile to standalone CWL v1.2 or Nextflow DSL2. Steps run directly on your host or inside Docker, Podman, or Singularity containers, from a laptop to a cloud machine to an HPC cluster.

```text
AUTHOR / IMPORT           CHECK & INSPECT            COMPILE & RUN
---------------           ---------------            -------------
Python   Tool / Workflow ─┐                        ┌─> CWL v1.2      (cwltool, Toil)
.wic     tool / workflow ─┼─> Typed Kernel (ABT)  ─┴─> Nextflow DSL2 (nextflow)
CWL      .cwl            ─┤   Types · No cycles
Nextflow .nf / nf-core   ─┤   E101-E504 · draw()       Host OR Docker / Podman /
Legacy   0.0.1 .wic      ─┘   .wic 0.2.0 export        Singularity · Local, SSH,
                                                       Slurm, PolusAI/compute
```

## Choose your starting point

Whether you are running your first three-command script or designing a new compiler target, start where you are:

| If you are… | Start here |
|---|---|
| **New to workflow engines** (you run commands or scripts by hand and want repeatable, visual runs) | [Install](docs/get-started/install.md) → [Quickstart](docs/get-started/quickstart.md) |
| **A bioinformatician, imaging, or ML scientist** (real cohorts, optional containers, existing `.cwl` / `nf-core` tools, Slurm) | [Guided Pipeline](docs/get-started/guided-pipeline.md) → [Mixing CWL & Nextflow](docs/authoring/mixing-ecosystems.md) → [Sites (SSH & Slurm)](docs/execution/sites.md) |
| **A Python SDK / notebook power user** (building tools & pipelines dynamically, `draw()`, `start()`, `run_async()`) | [Writing Tools](docs/authoring/writing-tools.md) → [Python API Reference](docs/reference/python-api/index.rst) |
| **A language designer or compiler developer** (neutral ABT kernel, strict types, `door <= dynamics` conformance, adding doors) | [Architecture & Mental Model](docs/concepts/architecture-and-model.md) → [Compiler Architecture](docs/dev/architecture.md) → [Contributing](docs/dev/contributing.md) |

Full documentation is published on [Read the Docs](https://sophios.readthedocs.io/en/latest/).

---

## Quick install

1. **Create a Python 3.12+ environment** with Node.js (used by `cwltool`) and Graphviz (optional, for workflow drawings):

   ```bash
   conda create --name sophios --channel conda-forge python=3.12 nodejs=26 graphviz
   conda activate sophios
   ```

2. **Install Sophios** (includes `cwltool` and `Toil`):

   ```bash
   python -m pip install sophios
   ```

3. **Optional — Containers and/or Nextflow:**
   - **Containers are optional.** Tools without a `container` field run directly on your machine using whatever programs are installed in your environment. To run containerized tools, install and start [Docker](https://docs.docker.com/get-docker/), Podman, or Singularity/Apptainer.
   - **Nextflow target & `.nf` import:** `conda install --channel conda-forge --channel bioconda nextflow=26.10.5 openjdk=17`.

4. **Verify your install** with a sample workflow from this repository:

   ```bash
   git clone https://github.com/PolusAI/sophios.git
   mkdir sophios-check && cd sophios-check
   sophios --yaml ../sophios/docs/cookbook/greeting.wic --run_local --quiet
   ```

   Expect `Success! Runner outputs are under ...` pointing to a folder containing `greeting.txt`. See the [Install Guide](docs/get-started/install.md) for zero-Docker host verification, WSL 2 notes, and troubleshooting.

---

## 1. Write a reproducible tool (program) and use it immediately

Wrap any CLI command or script as a typed, self-contained `Tool` — with or without `container=`. Here `wc -w` becomes a reusable tool that exports straight to `word_count.wic` and runs inside a three-step workflow:

```python
# count_words.py
"""Build a tool in Python, then run it in a workflow."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout
from sophios.api.python.types import File

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

wc_inputs = Inputs(text=File)
wc_outputs = Outputs(counts=stdout('counts.txt'))
word_count = Tool(
    'word_count',
    inputs=wc_inputs,
    outputs=wc_outputs,
    container='debian:bookworm-slim',
    command=['wc', '-w', wc_inputs.text],
)


def workflow() -> Workflow:
    """Create a file, write a line into it, and count its words."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    count = Step('word_count', word_count).bind(text=append.outputs.file)
    outputs = Outputs(counts=count.outputs.counts)
    return Workflow('count_words', steps=[touch, append, count], outputs=outputs)


if __name__ == '__main__':
    word_count.write('word_count.wic')
    workflow().run()
```

Omit `container='debian:bookworm-slim'` and `word_count` runs your host's local `wc` directly with zero container overhead. See [Writing Tools](docs/authoring/writing-tools.md) for scripts (`bash`, `python3`, `Rscript`), optional/repeated flags, file staging, companions (`.bam`/`.bai`), and GPU/CPU resource declarations.

---

## 2. Write a workflow in `.wic` or Python — they are the same language

Both files below live in `docs/cookbook/` and elaborate to the exact same workflow (verified in CI). You can round-trip freely between them with `workflow().write()` and `Workflow.from_wic(...)`:

```yaml
# greeting.wic
workflow: greeting
steps:
  touch:
    run: touch.cwl
    in:
      filename: greeting.txt
    out:
      file: !& empty_file
  append:
    run: append.cwl
    in:
      file: !* empty_file
      str: Hello, Sophios
    out:
      file: !& greeting_file
  cat:
    run: cat.cwl
    in:
      file: !* greeting_file
    out:
      output: !& message
outputs:
  greeting: !* greeting_file
  message: !* message
```

```python
# greeting.py
"""Create a file, write a greeting into it, and read it back."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """The same three steps as greeting.wic."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=append.outputs.file)
    outputs = Outputs(greeting=append.outputs.file, message=cat.outputs.output)
    return Workflow('greeting', steps=[touch, append, cat], outputs=outputs)


if __name__ == '__main__':
    workflow().run()
```

From `docs/cookbook/`, check, draw, or run either form:

```bash
sophios --yaml greeting.wic --check        # check types, paths & machine without running
sophios --yaml greeting.wic --graphviz     # render DAG diagram
sophios --yaml greeting.wic --run_local    # run with cwltool (or add --target nextflow)
python greeting.py                         # run the identical workflow from Python
```

---

## Key capabilities

- **Optional, first-class containerization:** Run host commands and Conda scripts directly, or attach Docker, Podman, or Singularity images per tool — mix both freely in the same workflow.
- **First-class CWL & Nextflow composition:** Import existing CWL and Nextflow tools and workflows (including `nf-core`) unchanged. Same-ecosystem workflows run natively on their target with zero opacity limitations; portable tools compile to both targets, and cross-compiling an engine-specific step refuses loudly with `E301` ([Mixing CWL & Nextflow](docs/authoring/mixing-ecosystems.md)).
- **Typed automatic edge inference:** Drop typed steps into a workflow and Sophios wires them by file format, companions, and types (with optional depth-1 converters, duplicate-sink refusal, `E208` strict mode, and `.write(explicit=True)` to freeze all inferred edges).
- **Catch mistakes before launch:** Static checking catches typos, type mismatches, missing inputs, non-exhaustive `match` arms, and file format/encoding/companion mismatches (`E101`–`E504`, `sophios --explain <code>`), with zero possible dependency cycles.
- **Expressive workflow control flow:** `each` scatter (lockstep, nested, `drop_nulls`), `when` conditions, exhaustive `match` on `Enum`/`Opt`/`Sum`, `choose`, relational `zip`/`product`/`flatten`/`group_by`/`join`, and per-item `on_failure: tolerate`.
- **Standalone output, zero lock-in:** Emit plain CWL v1.2 or tree-shaken Nextflow DSL2 pipelines that run directly with `cwltool`, `Toil`, or `nextflow` without Sophios installed.
- **Zero-install remote & HPC runs:** Submit from your laptop to a remote machine or Slurm cluster over plain SSH ([Sites](docs/execution/sites.md)) or to `PolusAI/compute` ([The Compute Service](docs/execution/compute-service.md)) with the same `RunConfig`.

---

## License

MIT; see [LICENSE](LICENSE).
