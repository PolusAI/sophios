# Mixing CWL & Nextflow Ecosystems

You do not need to rewrite existing bioinformatics or imaging tools to adopt Sophios. You can import unmodified CWL tools and workflows, Nextflow DSL2 processes and workflows, and `nf-core` modules and subworkflows directly into a statically typed Sophios workflow.

## The guarantee: same-ecosystem runs natively; `E301` is cross-target only

- **Same-ecosystem workflows have zero opacity limitations.** Import Nextflow or `nf-core` tools and subworkflows, mix them with other Nextflow steps, native `.wic`/Python tools, or declarative `.cwl` tools, and compile to `--target nextflow` — Nextflow runs the imported code verbatim. The same guarantee holds in reverse for CWL tools and workflows on `--target cwl`.
- **`E301` applies only when cross-compiling or cross-mixing opaque features:** asking `--target cwl` to run Groovy/`nf-core` logic, asking `--target nextflow` to run CWL JavaScript or CWL subworkflows, or combining both kinds of opaque step in one workflow.

```text
WORKFLOW CONTENTS                             --target cwl   --target nextflow
--------------------------------------------  -------------  -----------------
Native Python / .wic tools only               YES            YES
Nextflow / nf-core + native (+ port. .cwl)    E301*          YES (guaranteed)
CWL (any, incl. JS/WF) + native (+ port. .nf) YES (guar.)    E301*
Portable .cwl + portable .nf + native         YES            YES
Opaque .cwl (JS/WF) + opaque .nf (nf-core)    E301           E301
                                              (*only if opaque step present)
```

---

## How referencing foreign tools works

Any `run:` in `.wic` — or `Tool.load(...)` / `Workflow.load(...)` in Python — accepts all four ecosystems side by side:

| Reference | Door invoked | What it loads |
|---|---|---|
| `my_tool` or `my_tool.wic` | Native surface | Portable 0.2.0 `.wic` tool or workflow |
| `samtools_faidx.cwl` | `doors/cwl` (`cwl-utils`) | CWL v1.0 / v1.1 / v1.2 `CommandLineTool` or `Workflow` |
| `hisat2_align_pe.nf#HISAT2_ALIGN` | `doors/nextflow` (`nf-lang`) | Specific DSL2 process or named workflow in a `.nf` file |
| `main.nf` | `doors/nextflow` (`nf-lang`) | Default entry workflow of a Nextflow DSL2 pipeline |

:::{admonition} Nextflow import requirement
:class: note

Reading `.nf` files uses Nextflow's own `nf-lang` `ScriptParser` (supporting both DSL2 v1 and typed v2 syntax; legacy DSL1 is rejected). That requires `nextflow` and Java installed on your authoring machine ({ref}`Install: Nextflow <install-nextflow>`). Reading `.cwl` and `.wic` files does not require Nextflow.
:::

---

## Case 1: Portable cross-ecosystem workflow (runs on BOTH CWL and Nextflow)

When a foreign `.cwl` tool or `.nf` process is declarative (no arbitrary inline JavaScript or Groovy script logic), Sophios lifts it into a **portable Kernel `ExecTask` or `ScriptTask`**. Once lifted, the workflow forgets which language the tool originally came from and compiles cleanly to **both** CWL and Nextflow.

This verbatim fixture from Sophios's CI suite wires two unmodified `common-workflow-library/bio-cwl-tools` adapters around an unmodified `nextflow-io/training` Nextflow process:

```text
  reads_1, reads_2 ──> [ cutadapt-paired.cwl ]  (upstream bio-cwl-tools)
                              │  trimmed_reads_1, trimmed_reads_2
                              ▼
  index_zip ────> [ hisat2_align_pe.nf#HISAT2_ALIGN ]  (Seqera training)
                              │  aligned_bam
                              ▼
                       [ fastqc_2.cwl ]  (upstream bio-cwl-tools)
                              │
                              ▼
                  outputs: aligned_bam, fastqc_html, fastqc_summary, reports
```

```{literalinclude} ../../tests/properties/doors/fixtures/third_party/hybrid_portable_rnaseq.wic
:language: yaml
:caption: tests/properties/doors/fixtures/third_party/hybrid_portable_rnaseq.wic
```

Compile and execute this **exact** workflow on either target:

```bash
# Run the BioCWL + Nextflow hybrid on cwltool / Toil
sophios run hybrid_portable_rnaseq.wic -t cwl

# Run the exact same hybrid as a standalone Nextflow DSL2 pipeline
sophios run hybrid_portable_rnaseq.wic -t nextflow
```

In Python, loading the exact same files with `Tool.load(...)` builds the identical workflow:

```python
from sophios.api.python import Inputs, Step, Tool, Workflow
from sophios.api.python.types import File

trim_tool = Tool.load("./bio_cwl_tools/cutadapt-paired.cwl")
align_tool = Tool.load("./seqera_training/hisat2_align_pe.nf#HISAT2_ALIGN")
qc_tool = Tool.load("./bio_cwl_tools/fastqc_2.cwl")

wf_in = Inputs(reads_1=File, reads_2=File, index_zip=File)
trim = Step("trim", trim_tool).bind(
    reads_1=wf_in.reads_1,
    reads_2=wf_in.reads_2,
    minimum_length=20,
)
align = Step("align", align_tool).bind(
    read1=trim.outputs.trimmed_reads_1,
    read2=trim.outputs.trimmed_reads_2,
    index_zip=wf_in.index_zip,
)
bam_qc = Step("bam_qc", qc_tool).bind(
    reads_file=align.outputs.bam,
    format_enum="bam",
)

flow = Workflow(
    "hybrid_portable_rnaseq",
    inputs=wf_in,
    steps=[trim, align, bam_qc],
)
flow.compile(target="cwl")
flow.compile(target="nextflow")
```

---

## Case 2: Composing unmodified `nf-core` subworkflows with BioCWL tools

Real `nf-core` modules and subworkflows often use Groovy `task.ext.args`, tuple meta maps (`[meta, bam]`), and brace-glob output patterns. Sophios does **not** pretend to translate arbitrary Groovy into CWL JavaScript — instead it imports those processes and subworkflows with their exact typed input/output signatures as **`OpaqueTask('nextflow')`**.

Because the BioCWL steps (`samtools_faidx.cwl`, `samtools_index.cwl`, `deeptools_plotCoverage.cwl`) are declarative, they lift to portable tasks and lower straight into Nextflow right alongside the unmodified `nf-core` subworkflows!

```text
  ref_fasta ─> [ bio-cwl-tools: samtools_faidx.cwl ]  (portable -> NF)
  reads ─────> [ seqera: hisat2_align_pe.nf ]         (portable -> NF)
                      │
                      ▼
                [ nf-core: BAM_SORT_STATS_SAMTOOLS ]    (opaque NF subworkflow)
                      │  opt_sorted_bam: Opt(Record(meta, bam))
                      ▼
                [ match: Some -> opt_sorted_bam.bam | Null -> raw_bam ]
                      │
                      ▼
               [ bio-cwl-tools: samtools_index.cwl ]  (portable -> NF)
                      │
                      ▼
                [ bio-cwl-tools: deeptools_plotCoverage.cwl ]
                [ nf-core: MULTIQC ]                    (opaque NF module)
```

```{literalinclude} ../../tests/properties/doors/fixtures/third_party/hybrid_nfcore_bam_qc.wic
:language: yaml
:caption: tests/properties/doors/fixtures/third_party/hybrid_nfcore_bam_qc.wic
```

Upstream `nf-core` modules emit `tuple val(meta), path(...)` channels, which Sophios lifts as `Record(meta, <file>)` — so `flagstat_tuple.flagstat` and `multiqc_tuple.report` unpack the `File` from its `(meta, file)` tuple.

Notice what happens when you compile `hybrid_nfcore_bam_qc.wic`:

- **`--target nextflow` succeeds** and executes end-to-end under Docker/Singularity, preserving the verbatim `nf-core` subworkflow and wiring the BioCWL tools directly around it with full static type checking (including `match` on `opt_sorted_bam`!).
- **`--target cwl` refuses immediately with `E301` (`opaque_foreign`)**, naming the exact `nf-core` steps that depend on Nextflow/Groovy semantics so you never get silently broken output.

---

## Quick decision table: what runs where?

| Step kind | Compiles to `--target cwl`? | Compiles to `--target nextflow`? |
|---|---|---|
| Native 0.2.0 `Tool` / `.wic` tool | Yes | Yes |
| Declarative `.cwl` `CommandLineTool` (no JS/shell) | Yes | Yes |
| `.cwl` tool with JS `$(...)`, `ShellCommandRequirement`, or `.cwl` `Workflow` | Yes | Refused with `E301` |
| Declarative `.nf` DSL2 process (no Groovy closures / brace globs) | Yes | Yes |
| `.nf` process/subworkflow with Groovy `task.ext`, brace globs, or `nf-core` channel plumbing | Refused with `E301` | Yes |

For the deeper compiler rationale behind this boundary, read [Portable vs. Opaque Tools](../concepts/portable-vs-opaque.md).
