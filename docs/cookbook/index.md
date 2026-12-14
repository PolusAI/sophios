# Cookbook

Every recipe below is backed by a **CI-verified pair** of files in `docs/cookbook/`: `<name>.py` and `<name>.wic`. On every push, `tests/core/wic/test_cookbook.py` verifies that both files elaborate to the **exact same alpha-equivalent Kernel workflow** and that `.write()` round-trips cleanly back to that workflow.

---

## Running any recipe

From `docs/cookbook/` in a checkout of Sophios (which uses the repository's `sophios.toml` to locate `cwl_adapters/`):

::::{tab-set}
:::{tab-item} Python
:sync: python

```bash
cd sophios/docs/cookbook
python greeting.py
```

Or compile without executing:

```python
from greeting import workflow

compiled = workflow().compile(target="cwl")
print(compiled.artifact.files[compiled.artifact.root_file])
```

:::
:::{tab-item} .wic
:sync: wic

```bash
cd sophios/docs/cookbook
sophios --yaml greeting.wic --run_local
# Or compile only:
sophios --yaml greeting.wic --generate_cwl_workflow
```

:::
::::

---

## Core workflow recipes

| Recipe (`docs/cookbook/`) | Demonstrates | Deep-dive guide |
|---|---|---|
| `greeting` | Three-step linear pipeline (`touch -> append -> cat`) with explicit wiring | [Quickstart](../get-started/quickstart.md) |
| `greeting_input` | Workflow input parameter supplied at runtime (`--inputs_file` / `inputs=`) | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |
| `greeting_output` | Exposing intermediate files under explicit workflow output names | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |
| `greeting_graph` (+ `shout.cwl`, `word_count.cwl`, `combine.cwl`) | Branching (fan-out) and joining (fan-in) across parallel steps | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |
| `two_lines`, `renamed_step` | Invoking the same tool twice under distinct step names | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |
| `nested` (+ `make_greeting.wic`) | Calling a `.wic` workflow as a reusable subworkflow step | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |
| `record` (+ `concat.cwl`) | Combining multiple upstream outputs into a single `List(File)` input | [Workflows, Steps & Wiring](../authoring/workflows-and-wiring.md) |

---

## Files, tools & control-flow recipes

| Recipe (`docs/cookbook/`) | Demonstrates | Deep-dive guide |
|---|---|---|
| `cat_file` | Runtime `File` input (`data.txt` beside workflow) | [Files, Directories & Paths](../authoring/files-and-paths.md) |
| `file_in_place` (+ `word_count.cwl`, `hello.txt`) | Baking a literal `File` path directly into a step binding | [Files, Directories & Paths](../authoring/files-and-paths.md) |
| `greet_many` | Chained `each` scatter across a list of sample values | [Control Flow & Data Shaping](../authoring/control-flow.md) |
| `scatter` | Cartesian product (`product`) + `each` (runs on both CWL and Nextflow) | [Control Flow & Data Shaping](../authoring/control-flow.md) |
| `greeting_if`, `when` | Guarded step execution with `when:` (`Opt` output wrapping) | [Control Flow & Data Shaping](../authoring/control-flow.md) |
| `greeting_match` (+ `word_count.cwl`, `line_count.cwl`) | Exhaustive `Enum` dispatch with `match:` | [Control Flow & Data Shaping](../authoring/control-flow.md) |
| `optional_file` (+ `word_count.cwl`) | Exhaustive `Some` / `Null` matching on an `Opt(File)` | [Control Flow & Data Shaping](../authoring/control-flow.md) |
| `tally_words`, `tool_document` | Portable 0.2.0 `tool:` defined identically in Python and `.wic` | [Writing Tools](../authoring/writing-tools.md) |
| `tool_words` | Command combinators (`.opt`, `.repeat`, lambdas) + all 5 output capture sources | [Writing Tools](../authoring/writing-tools.md) |
| `value_in_place`, `workflow_input`, `explicit_edge`, `named_output` | Focused minimal one-concept recipes | [`.wic` Language Reference](../reference/wic-language.md) |
| `watched` (+ `watched.watch.yml`) | Runner-neutral live observation (`Watch` on `RunConfig` / `--watch`) | {ref}`Live observation <local-realtime>` |

---

## Cross-ecosystem hybrid recipes (`tests/properties/doors/fixtures/third_party/`)

- **`hybrid_portable_rnaseq.wic`** — Chains verbatim upstream `bio-cwl-tools` (`cutadapt-paired.cwl`, `fastqc_2.cwl`) around `nextflow-io/training` (`hisat2_align_pe.nf#HISAT2_ALIGN`); compiles and executes on **both** CWL and Nextflow. See [Mixing CWL & Nextflow Ecosystems](../authoring/mixing-ecosystems.md).
- **`hybrid_nfcore_bam_qc.wic`** — Chains verbatim `bio-cwl-tools` (`samtools_faidx`, `samtools_index`, `deeptools_plotCoverage`) around unmodified `nf-core` `BAM_SORT_STATS_SAMTOOLS` + `MULTIQC`; executes on Nextflow under Docker.

---

## Adding a new recipe pair

1. Add `<name>.py` (defining `workflow() -> Workflow` or `tool() -> Tool`) and `<name>.wic` in `docs/cookbook/`.
2. If the workflow requires runtime inputs without defaults, list `<name>` under `fragments` in `docs/cookbook/config_ci.json` so CI compiles it without trying to execute it empty.
3. Verify equivalence, round-trip, and CWL validation:

```bash
pytest tests/core/wic/test_cookbook.py tests/core/wic/test_cookbook_compile.py
```
