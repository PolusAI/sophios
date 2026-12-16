# Command-Line Reference

The `sophios` command checks, compiles, draws, runs, and imports workflows from the terminal. All subcommand tables below are rendered directly from `src/sophios/cli.py` on every build.

---

## Common commands

```bash
# Check syntax, types, target lowering, and machine readiness (writes nothing)
sophios check workflow.wic

# Compile to standalone CWL v1.2 (or Nextflow DSL2) without running
sophios compile workflow.wic
sophios compile workflow.wic -t nextflow -o build

# Compile and run locally
sophios run workflow.wic
sophios run workflow.wic -t nextflow -- -resume

# Prepare artifacts, pull images, and write run.sh without executing
sophios run workflow.wic --script-only

# Render Graphviz diagrams (.wic.gv, .wic.gv.png, .svg)
sophios draw workflow.wic --label-edges

# Import .cwl, .nf, or legacy 0.0.1 .wic into current 0.2.0 .wic
sophios import tool.cwl -o tool.wic
sophios import module.nf#PROCESS -o process.wic
sophios import legacy_workflow.wic -o modern_workflow.wic

# Explain any diagnostic code (E101-E504)
sophios explain E203

# Write Draft-07 JSON Schema for editor autocomplete
sophios schema
```

---

## Subcommands (auto-generated from `sophios.cli`)

<!-- cli-flag-tables -->

---

## Exit codes

| Exit code | Meaning |
|---|---|
| `0` | Success (`check`, `compile`, `draw`, `run`, `import`, `explain`, `schema`) |
| `1` | Compile, pre-flight, or CLI error (`E1xx`–`E4xx`, printed to `stderr`) |
| `2` | Invalid CLI arguments (`argparse`) |
| Runner exit code | When `sophios run` launches a runner that fails, Sophios exits with the runner's own non-zero exit code (`E501`/`E502`) |

---

## Mapping CLI commands to the Python API

| CLI | Python (`sophios.api.python` & `sophios.runners`) |
|---|---|
| `sophios check w.wic` | `flow.check(...)` |
| `sophios compile w.wic -t ... -o dir` | `flow.compile(target=..., out_dir=...)` |
| `sophios run w.wic` | `flow.run(...)` |
| `sophios run w.wic --script-only` | `flow.run(generate_run_script=True)` |
| `sophios run w.wic -i job.yml` | `flow.run(inputs=Inputs.load("job.yml"))` |
| `sophios run w.wic --outdir results` | `flow.run(config=RunConfig("results"))` |
| `sophios run w.wic --basepath build` | `flow.run(basepath="build")` |
| `sophios run w.wic --runner toil-cwl-runner` | `flow.run(runner=Toil(...))` |
| `sophios run w.wic --engine singularity` | `flow.run(runner=Cwltool(container_engine="singularity"))` / `Nextflow(container_engine="singularity")` |
| `sophios run w.wic --cache-dir cache` | `flow.run(runner=Cwltool(cachedir="cache"))` |
| `sophios run w.wic -t nextflow -- -resume` | `flow.run(runner=Nextflow("-resume"))` |
| `sophios draw w.wic --label-edges` | `flow.draw(label_edges=True)` |
