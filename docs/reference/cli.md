# Command-Line Reference

The `sophios` command compiles, checks, draws, runs, and imports workflows from the terminal. All flag tables below are rendered directly from `src/sophios/cli.py` on every build.

---

## Common commands

```bash
# Check syntax, types, target lowering, and machine readiness (writes nothing)
sophios --yaml workflow.wic --check

# Compile to standalone CWL v1.2 (or Nextflow DSL2) without running
sophios --yaml workflow.wic --generate_cwl_workflow
sophios --yaml workflow.wic --target nextflow

# Compile and run locally
sophios --yaml workflow.wic --run_local
sophios --yaml workflow.wic --target nextflow --run_local

# Render Graphviz diagram (.gv and .gv.png)
sophios --yaml workflow.wic --graphviz --graph_label_edges

# Import .cwl, .nf, or legacy 0.0.1 .wic into current 0.2.0 .wic
sophios import tool.cwl -o tool.wic
sophios import module.nf#PROCESS -o process.wic
sophios import legacy_workflow.wic -o modern_workflow.wic

# Explain any diagnostic code (E101-E504)
sophios --explain E203

# Generate Draft-07 JSON Schema for editor autocomplete
sophios --generate_schemas
```

---

## Flags (auto-generated from `sophios.cli`)

<!-- cli-flag-tables -->

---

## Exit codes

| Exit code | Meaning |
|---|---|
| `0` | Success (`--check`, compile, draw, `--run_local`, `import`, `--explain`) |
| `1` | Compile, pre-flight, or CLI error (`E1xx`–`E4xx`, printed to `stderr`) |
| `2` | Invalid CLI arguments (`argparse`) |
| Runner exit code | When `--run_local` launches a runner that fails, Sophios exits with the runner's own non-zero exit code (`E501`/`E502`) |

---

## Mapping CLI flags to the Python API

| CLI | Python (`sophios.api.python` & `sophios.runners`) |
|---|---|
| `--check` | `flow.check(...)` |
| `--generate_cwl_workflow` / `--target nextflow` | `flow.compile(target=..., out_dir=...)` |
| `--run_local` | `flow.run(...)` |
| `--inputs_file job.yml` | `flow.run(inputs=Inputs.of(...))` or `flow.run(inputs=Inputs.load("job.yml"))` |
| `--outdir results` | `flow.run(config=RunConfig("results"))` |
| `--basepath build` | `flow.run(basepath="build")` |
| `--cwl_runner toil-cwl-runner` | `flow.run(runner=Toil(...))` |
| `--container_engine singularity` | `flow.run(runner=Cwltool(container_engine="singularity"))` / `Nextflow(container_engine="singularity")` |
| `--cachedir cache` | `flow.run(runner=Cwltool(cachedir="cache"))` |
| `--passthrough_flags yes -resume` | `flow.run(runner=Nextflow("-resume"))` |
| `--graphviz --graph_label_edges` | `flow.draw(label_edges=True)` |
