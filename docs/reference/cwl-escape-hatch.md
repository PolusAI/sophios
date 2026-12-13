# CWL Escape Hatch (`legacy.CommandLineTool`)

Prefer portable 0.2.0 `Tool(...)` / `tool:` `.wic` ([Writing Tools](../authoring/writing-tools.md)) for new tools — they compile cleanly to both CWL and Nextflow.

Use `sophios.api.python.legacy.CommandLineTool` when a tool genuinely requires a CWL-only feature that `.wic` cannot express: inline JavaScript (`$(...)` / `${...}`), custom `outputEval`, `ShellCommandRequirement`, or specialized CWL extensions. Wrap the result with `Tool.from_clt(clt)` to compose it inside any 0.2.0 workflow.

---

## Building and bridging a CWL tool in Python

```python
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow
from sophios.api.python.legacy import CommandLineTool, Input, Inputs, Output, Outputs, cwl

index_stats = (
    CommandLineTool(
        "index_stats",
        Inputs(bam=Input(cwl.file, position=1, format="edam:format_2572", secondary_files=".bai")),
        Outputs(stats=Output.stdout()),
    )
    .base_command("samtools", "idxstats")
    .stdout("$(inputs.bam.nameroot).idxstats.txt")
    .docker("quay.io/biocontainers/samtools:1.21--h50ea8bc_0")
    .edam()
)

# Validate directly against cwltool's schema before composing
index_stats.validate()

stats = Step("index_stats", Tool.from_clt(index_stats)).bind(bam=Path("sample.bam"))
compiled = Workflow("bam_stats", steps=[stats]).compile(target="cwl")
```

Declarative `CommandLineTool` definitions (without JS or shell commands) still lift into portable Kernel `ExecTask` values via `Tool.from_clt(...)` and compile to Nextflow too. Tools using JavaScript or `ShellCommandRequirement` remain `OpaqueTask('cwl')` and compile to `--target cwl` only (`E301` on Nextflow).

---

## Essential CWL v1.2 rules to keep in mind

### 1. Expressions (`$(...)` and `${...}`)

- Parameter references like `$(inputs.reads.nameroot)` are declarative and work on both targets.
- Computation expressions (`$(self * 1024)`) and JS function bodies (`${ return self[0].size > 0; }`) require Node.js on the execution host and automatically add `InlineJavascriptRequirement` in `CommandLineTool`.
- Expressions are opaque strings to Python — misspelled input names inside `$(...)` are caught by the CWL runner at runtime, not at Python build time.

### 2. Output collection (`glob`, `load_contents`, `output_eval`)

- Outputs are collected **only** from the tool's working directory (files written to `/tmp` are ignored).
- `File` requires exactly one `glob` match; `cwl.optional(cwl.file)` allows zero matches (`null`); `cwl.array(cwl.file)` collects all matches sorted by name.
- `load_contents=True` reads up to 64 KiB of each matched file into `self[i].contents` for `output_eval`. Always guard `if (!self[0]) return null;` when a glob may be empty.

### 3. File values, staging, and secondary files

- Input files are mounted read-only outside the working directory. Call `.stage(inputs.x, writable=True)` to stage a writable copy into the working directory (`InitialWorkDirRequirement`).
- `secondary_files='.bai'` requires `sample.bam.bai`; `'^.bai'` strips the last extension (`sample.bai`). Missing secondary files abort the step before the command runs.
- `format='edam:format_2572'` with `.edam()` enforces strict EDAM format matching.

### 4. Containers, resources, environment, network, and shells

- `.docker(image)` pulls from a registry (`dockerPull`). For local-only images, pass `.docker(docker_image_id='my-tool:dev')` so Sophios skips pulling.
- `.resources(cores=4, ram=16000)` specifies `coresMin` and `ramMin` in MiB.
- Containers do not inherit shell env vars (use `.env_var(name, value)`) and run with **no network** unless `.network_access(True)` is set.
- CWL command lines are not shells — pipes (`|`), redirects (`>`), and globs (`*`) are quoted literally unless you call `.shell_command()` and pass `shell_quote=False` on the shell argument. Always run shell pipelines under `bash -euo pipefail`.

For full method signatures, see the [Legacy CWL API Reference](python-api/legacy-cwl.rst).
