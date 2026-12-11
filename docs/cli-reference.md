# Command-line reference

This page lists what the `sophios` command can do, every flag it takes, and
the exit codes it ends with. Use it to look up a flag; the pages under
**Run and manage** show the flags at work.

```text
sophios --yaml WORKFLOW (--generate_cwl_workflow | --check | --run_local | --generate_run_script) [options]
sophios import SOURCE [-o OUTPUT] [--scaffold]
sophios --generate_schemas | --explain CODE | --version | --help
```

A flag is spelled with underscores (`--run_local`). A shortened flag is not
accepted, and a flag Sophios does not know is an error, unless
`--passthrough_flags yes` sends it on to the [runner](words.md#runner).

## What to do

With `--yaml`, give exactly one of these:

| Flag | Sophios |
|---|---|
| `--generate_cwl_workflow` | writes the workflow as CWL, with its job file, and stops |
| `--check` | checks the workflow and this machine, without running anything |
| `--run_local` | checks, fetches the container images, and runs the workflow |
| `--generate_run_script` | checks, fetches the container images, and writes `run.sh`, a script that runs the workflow later |

Without one of them the command writes the workflow and then asks for one.
Under `--target nextflow`, `--check`, `--run_local` and
`--generate_run_script` work as above, and with none of them the command
writes the [Nextflow](nextflow.md) files.

`sophios import` turns a CWL file, a Nextflow process (`file.nf#NAME`) or an
old `.wic` file into a current `.wic` file, printed or written to `-o`
([Converting](converting.md#bring-in-a-cwl-tool-or-a-nextflow-process)).
`--generate_schemas`, `--explain` and `--version` take no `--yaml`.

## Flags

<!-- cli-flag-tables -->

The flags that change how connections are found, such as
`--inference_disable`, change only how files in the old format are read
([Moving from the old format](old-format.md)).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | done; for `--check`, nothing is in the way of a run |
| `1` | a problem Sophios reported (its messages are on stderr), a failure Sophios did not expect (one line on stderr, the details in `error_<workflow>.txt`), or no mode flag was given |
| `2` | a mistake on the command line: an unknown flag, a missing file, a code `--explain` does not have |
| the runner's | a run that ended with that exit code |
| `130` | stopped with Ctrl-C |

## The same options from Python

`Workflow.run()`, and `Workflow.start()` and `Workflow.run_async()` with the
same arguments ([Follow a run from Python](running.md#follow-a-run-from-python)),
take the running options as values. The runner is `runner=Cwltool(...)`,
`Toil(...)` or `Nextflow(...)`, whose positional arguments reach the runner
as they are; the outputs folder is `config=RunConfig(folder)`; and the rest
are `inputs_file=` and `generate_run_script=`.

| Flag | Python |
|---|---|
| `--cwl_runner` | the runner: `Cwltool` or `Toil` |
| `--container_engine`, `--pull_dir` | the runner's `container_engine=`, `pull_dir=` |
| `--cachedir` | `Cwltool(cachedir=)`; Toil has none |
| `--no_provenance` | the runner's `provenance=False` |
| `--docker_remove_entrypoints` | the runner's `remove_entrypoints=True` |
| `--ignore_docker_install`, `--ignore_docker_processes` | the runner's `ignore_install=`, `ignore_processes=` |
| `--passthrough_flags yes` and the flags | the runner's positional arguments |
| `--outdir` | `config=RunConfig(folder)`; a relative folder is read from its `relative_to`, else from the current folder |
| `--inputs_file`, `--generate_run_script` | `inputs_file=`, `generate_run_script=` |
| `--quiet` | `Cwltool(quiet=)`; the command line is not quiet unless asked, Python is; Toil has none |

`Nextflow` takes its flags and `container_engine=`, `docker` or
`singularity`. With `target='nextflow'`, `inputs_file=` is refused, and so is
a runner the target does not have. Each runner uses
`container_engine='docker'` unless told otherwise, as the command line does.

`Workflow.compile()` takes `target=`, `out_dir=` and `pack=`, and nothing
else. `Workflow.run()`, `start()` and `run_async()` take `policy=`, and
`target='nextflow'` to run the
[Nextflow](nextflow.md) pipeline instead; an
option only a CWL run reads is then refused. The options that change what
Sophios writes for CWL are command-line only, and `Workflow.draw()` takes the
drawing ones ([Drawing a workflow](drawing.md)).
