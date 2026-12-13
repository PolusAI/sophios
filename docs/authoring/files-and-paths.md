# Files, Directories & Paths

Most real bugs in scientific workflow engines happen at the filesystem boundary: relative paths resolving against the wrong working directory, missing index files (`.bai`, `.fai`), tools expecting writable directories, or files silently disappearing because a program wrote to `/tmp` instead of its task working directory.

This guide explains **exactly** how Sophios models files and directories, where paths resolve, and what happens inside the container on both CWL and Nextflow.

---

## `File` and `Dir` are typed values, not strings

In Sophios, a `File` or `Dir` is **never** silently interchangeable with a `String`:

- Passing a `String` to a `File` port (or a `File` to a `String` port) fails statically with **`E203`**.
- To pass a file or directory **literal** directly in a workflow (without making it a workflow input), use a `Path(...)` in Python or the `!ii` tag (or a plain path string bound to a `File`/`Dir` port) in `.wic`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/file_in_place.py
:language: python
:caption: docs/cookbook/file_in_place.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/file_in_place.wic
:language: yaml
:caption: docs/cookbook/file_in_place.wic
```

:::
::::

To pass a file at runtime instead of baking it into the workflow, declare a `File` input and pass the path in `inputs=` / `--inputs_file`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/cat_file.py
:language: python
:caption: docs/cookbook/cat_file.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/cat_file.wic
:language: yaml
:caption: docs/cookbook/cat_file.wic
```

:::
::::

---

## Where relative paths resolve

Knowing which directory anchors a relative path prevents almost every `E401` (`missing_path`) error:

```text
WHERE THE PATH IS WRITTEN                 ANCHOR DIRECTORY
----------------------------------------  --------------------------------------------------
Inside a .wic file (file_in_place.wic)    The folder containing that .wic file
In Python Path("data/reads.fq")           Local run: current working directory (or
                                          RunConfig(...).relative_to(dir) if set)
                                          Sites / Compute: MUST be relative to relative_to()
In --inputs_file job.yml                  The folder containing job.yml
In RunConfig("results")                   Local: current working directory (or relative_to)
                                          Sites / Compute: relative_to() (required!)
```

:::{warning} Never use `~` or `$ENV_VAR` in remote paths
Local shells expand `~` and `$HOME`, but remote `sites` and `compute` services never pass paths through a shell. Always give concrete POSIX paths (or paths relative to `RunConfig(...).relative_to('/shared/project')`).
:::

---

## Formats, encodings, and companion files

A bare `File` accepts any file. When correctness depends on file format, compression, or sidecar index files, encode that contract directly in the type:

```text
  File(bio/bam, gzip, companions=[.bai])
       ───────  ────  ──────────────────
        │        │     └─ sidecar files staged alongside the primary file
        │        └─────── optional compression: gzip | bgzip | zstd
        └──────────────── optional hierarchical format (slash prefix)
```

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python.types import Dir, File, Inputs

wf_in = Inputs(
    aligned=File("bio/bam", companions=[".bai"]),
    reads=File("bio/fastq", enc="gzip"),
    plate=Dir(of=File("image/tiff/ome")),
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
inputs:
  aligned: 'File(bio/bam, companions=[.bai])'
  reads: 'File(bio/fastq, enc=gzip)'
  plate: 'Dir(of=File(image/tiff/ome))'
```

:::
::::

### How format, encoding, and companion checking work

1. **Hierarchical formats:** `File(image/tiff/ome)` satisfies a port expecting `File(image/tiff)` or `File`, but `File(image/png)` does **not** (`E203`). CWL EDAM IRIs (such as `edam:format_2572`) round-trip faithfully through the CWL door.
2. **Encodings:** `enc` is one of `gzip`, `bgzip`, or `zstd`. Passing an uncompressed `File(bio/fastq)` to a tool expecting `File(bio/fastq, enc=gzip)` fails statically with `E203`.
3. **Companions (`.bai`, `.fai`, `.tbi`):** Companion suffixes travel with the primary file automatically.
   - On **CWL**, companions map to CWL `secondaryFiles` and are staged in the same directory as the primary file.
   - On **Nextflow**, Sophios emits a companion staging helper (`_nf_stage_companions`) that symlinks/copies every declared companion beside the primary file inside the task workdir and publishes companions alongside their primary file on output.
4. **Typed directories:** `Dir` can declare either a directory format (`Dir(bio/zarr)`) **or** a homogeneous element type (`Dir(of=File(image/tiff))`), never both.

---

## Filename projections inside tools

Inside a `Tool`'s `command`, `entrypoint`, `script`, `stage`, or `outputs`, you can access POSIX filename parts of any `File` or `Dir` input port without invoking JavaScript or shell string slicing:

| Projection | Applies to | Example input `/data/sample_01.fastq.gz` |
|---|---|---|
| `{reads.basename}` / `inp.reads.basename` | `File`, `Dir` | `sample_01.fastq.gz` |
| `{reads.nameroot}` / `inp.reads.nameroot` | `File` | `sample_01.fastq` |
| `{reads.nameext}` / `inp.reads.nameext` | `File` | `.gz` |

These projections are part of the neutral kernel (`PortRef`), so they lower identically to both CWL and Nextflow without making the tool opaque.

---

## Container working directory & staging (`stage:`)

When a tool runs inside a container (on CWL or Nextflow), its **working directory starts empty** and input files are mounted **read-only** at runner-chosen locations.

Two consequences follow immediately:

1. **Outputs must be written inside the working directory.** A program that writes to `/tmp/out.tsv` or `/app/results.csv` cannot have its output captured by `glob(...)` or `path(...)`.
2. **Use `stage:` when a tool expects a file at a specific path or needs to modify it.**

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
from sophios.api.python import Tool
from sophios.api.python.types import File, Inputs, Output, Outputs, Stage, StageText, path

inp = Inputs(table=File, threshold=String)
tool = Tool(
    "filter_table",
    inputs=inp,
    outputs=Outputs(cleaned=Output(File, path("input.csv"))),
    container="debian:bookworm-slim",
    stage=[
        Stage(inp.table, as_path="input.csv", writable=True),
        StageText("threshold={threshold}\n", as_path="config.ini"),
    ],
    script="cat config.ini >> input.csv\n",
)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
tool: filter_table
container: debian:bookworm-slim
inputs:
  table: File
  threshold: String
stage:
  - input: table
    as: input.csv
    writable: true
  - text: "threshold={threshold}\n"
    as: config.ini
script: |
  cat config.ini >> input.csv
outputs:
  cleaned: File = path("input.csv")
```

:::
::::

- **`Stage(port, as_path=..., writable=False)`** places the input `File` or `Dir` at `as_path` inside the workdir. Set `writable=True` when the program edits the file/directory in place.
- **`StageText(text, as_path=...)`** materializes a UTF-8 config file in the workdir, interpolating `{port}` placeholders safely before the command runs.

---

## Output folders written in place

Many scientific tools (especially imaging and segmentation plugins) accept an output directory argument such as `--outDir results`, create files inside it, and return that directory as an output.

In Sophios, **a value lives in one place**: you bind `outDir: results` (or `.bind(outDir=Path("results"))`) right on the step, without turning it into an artificial workflow input. What happens at runtime depends on the target and execution mode:

| Execution mode | `outDir: results` (name only) | `outDir: /data/masks/p1` (absolute path) |
|---|---|---|
| **Local CWL (`cwltool` / `Toil`)** | Sophios inserts the folder in the job file so the runner creates it, then delivers `results/` to `--outdir` | Written to `/data/masks/p1` when permitted by runner |
| **Local Nextflow** | Task creates `results/` inside its workdir and publishes `results/` into `-output-dir` | Refused on remote/service; local workdir uses relative name |
| **Sites (`Machine` / `Slurm`)** | Created empty in the run, copied into the outputs folder under `results/` | Refused (`E401`) — sites never write in place |
| **Compute service (`PolusAI/compute`)** | Created empty in the run, copied into the outputs folder under `results/` | On CWL: written **directly in place** (zero copy, ideal for terabyte outputs). On Nextflow: refused (`cmp001`). |

See {ref}`Sites <sites-outputs>` and {ref}`The Compute Service <compute-outputs>` for the complete folder safety rules (empty-folder checks, concurrent-run locks, and cleanup on failure).
