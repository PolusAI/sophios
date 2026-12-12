# The CWL you still need

After this page you will know the few rules of CWL that decide whether a
tool written in CWL works: where its outputs are collected from, what a file
value is, what a container gives the program and what it does not, and why
a command line is not a shell. You will also be able to write such a tool
from Python.

You need this page when a tool needs something a `.wic` tool cannot say,
such as a CWL expression (`$(...)`), or when you run CWL tools written by
someone else. A tool you write with `Tool` ([Writing tools in
Python](tool-builder.md)) does not need it.

## A CWL tool from Python

`sophios.api.python.legacy` holds a builder that writes a CWL
`CommandLineTool` for you. `Tool.from_clt(...)` turns what it builds into a
tool a step can run. This script builds a tool that reports how many reads
of a BAM file fall on each chromosome, and compiles a workflow that runs it
on `sample.bam`:

```python
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow
from sophios.api.python.legacy import CommandLineTool, Input, Inputs, Output, Outputs, cwl

index_stats = (
    CommandLineTool(
        'index_stats',
        Inputs(bam=Input(cwl.file, position=1, format='edam:format_2572', secondary_files='.bai')),
        Outputs(stats=Output.stdout()),
    )
    .base_command('samtools', 'idxstats')
    .stdout('$(inputs.bam.nameroot).idxstats.txt')
    .docker('quay.io/biocontainers/samtools:1.21--h50ea8bc_0')
    .edam()
)
stats = Step('index_stats', Tool.from_clt(index_stats)).bind(bam=Path('sample.bam'))
compiled = Workflow('bam_stats', steps=[stats]).compile()
```

The builder writes CWL; it does not change what CWL means. The
[runner](words.md#runner) runs every CWL tool by CWL's rules, and a tool
that breaks them fails when it runs, not when it is built. Each section
below is one rule, with the builder call that writes it. The
[CWL v1.2 CommandLineTool specification](https://www.commonwl.org/v1.2/CommandLineTool.html)
has the full story; you need it only when a section sends you there.

The code blocks after this one are excerpts: they reuse the imports above.

## Expressions

A string that holds `$(...)` or `${...}` is worked out by the runner when
the tool runs. There are three forms:

- `$(inputs.reads.nameroot)` reads a value. It sees `inputs`, `self` (the
  value being placed; in `output_eval`, the matched files) and `runtime`
  (`runtime.cores`, `runtime.ram`, `runtime.outdir`, `runtime.tmpdir`).
- `$(self * 1024)` is a JavaScript expression.
- `${ return self[0].size > 0; }` is the body of a JavaScript function.

JavaScript needs Node.js on the machine that runs the tool. The builder
declares it for you (`InlineJavascriptRequirement`) when any field holds
`$(` or `${`. To Python, an expression is only text: a reference to an input
that does not exist is found by the runner, when the tool runs.

```python
inputs = Inputs(
    reads=Input(cwl.file, position=2),
    memory_gb=Input(cwl.int, flag='-m', value_from='$(self * 1024)M', default=2),
)
outputs = Outputs(
    sorted_reads=Output(cwl.file, glob='$(inputs.reads.nameroot).sorted.bam'),
)
sort = (
    CommandLineTool('sort_reads', inputs, outputs)
    .base_command('samtools', 'sort')
    .argument('$(inputs.reads.nameroot).sorted.bam', prefix='-o', position=1)
)
```

A tool that uses JavaScript runs only on the CWL
[target](words.md#target); on the Nextflow target Sophios says so (`E301`)
before anything runs. A plain reference such as `$(inputs.bam.nameroot)`
works on both targets ([Nextflow](nextflow.md)).

## Where outputs come from

When the program ends, the runner collects each output from the tool's
working folder, and only from there:

- `glob` is matched in the working folder. A file the program writes
  elsewhere, such as `/tmp/result.csv`, is never collected.
- A `File` output that matches nothing fails the step, and so does one that
  matches more than one file. `cwl.optional(cwl.file)` makes no match a null
  value. `cwl.array(cwl.file)` collects every match, in the order of their
  names, not in the order the program wrote them.
- `load_contents=True` reads the start of each match (up to 64 KiB) into
  `contents`, and `output_eval` turns the matches (`self`) into the value.
  An `output_eval` that reads `self[0]` fails when nothing matched: write
  `if (!self[0]) return null;` first when that can happen.
- `Output.stdout()` and `Output.stderr()` are what the program prints; name
  their files with `.stdout(...)` and `.stderr(...)`.

```python
outputs = Outputs(
    table=Output(cwl.file, glob='results/summary.csv'),
    plots=Output(cwl.array(cwl.file), glob='*.png'),
    count=Output(cwl.int, glob='count.txt', load_contents=True,
                 output_eval='$(parseInt(self[0].contents))'),
    log=Output.stderr(),
)
report = CommandLineTool('report', Inputs(), outputs).base_command('make_report').stderr('report.log')
```

## File values

A `File` value is a small record, not a path. It has `class: File` and a
`location`. The runner fills in `path`, `basename`, `nameroot`, `nameext`,
`dirname`, `size` and `checksum`, which expressions read.

- The runner puts each input file, read-only, in a folder of its own
  choosing, and the tool's working folder starts empty. `.stage(inputs.x)`
  puts the input in the working folder under its own name, and
  `writable=True` lets the program change it there.
- Secondary files travel with the file. `secondary_files='.bai'` names
  `sample.bam.bai`, and `'^.bai'` replaces the ending: `sample.bai`. On an
  input they are required: without `sample.bam.bai`, the run of `bam_stats`
  above stops before the tool starts.
- `format` names the kind of file with a term from the EDAM ontology, such
  as `edam:format_2572` for BAM; `.edam()` declares where the term comes
  from. A file given to an input that declares a format must carry the same
  format, or the runner refuses it.

A `Directory` value is the same with `class: Directory`; `load_listing`
says how much of its content the tool sees (`no_listing`,
`shallow_listing`, `deep_listing`).

## Types

A type says what values an input or output takes. The runner checks every
value against it before the program starts, and Sophios checks every
connection against it before anything runs: an output given to an input of
another type stops the compile with `E203`. Give each output the exact type
and format of what the program writes.

```python
from sophios.api.python.legacy import Field, Fields

region = cwl.record(Fields(chrom=Field(cwl.string), start=Field(cwl.int), end=Field(cwl.int)), name='Region')
inputs = Inputs(
    mode=Input(cwl.enum('fast', 'sensitive'), flag='--mode'),
    regions=Input(cwl.optional(cwl.array(region))),
    label=Input('string?', flag='--label'),
)
```

| CWL | Builder | As text |
|---|---|---|
| `int`, `string`, `File`, `Directory`, ... | `cwl.int`, `cwl.string`, `cwl.file`, `cwl.directory`, ... | `'int'`, `'File'` |
| may be absent | `cwl.optional(t)` | `'int?'` |
| a list | `cwl.array(t)` | `'File[]'` |
| one of fixed words | `cwl.enum('a', 'b')` | |
| a record | `cwl.record(Fields(...))` | |
| any value | | `'Any'` |

[Types and records](types-and-records.md) shows how these types look in a
workflow.

## Containers

`.docker(image)` names the image to pull. Before a run, Sophios pulls every
image afresh, so the image must be in a registry; an image built only on
your machine fails that pull. For such an image write
`.docker(docker_image_id='my-tool:dev')`: Sophios does not pull it, and the
runner uses the image as it is.

The runner starts the container with the tool's command line as the
arguments of the image's `ENTRYPOINT`, when the image has one. Give the
whole command in `.base_command(...)` and prefer images without an
entrypoint: a tool that works only through an entrypoint cannot run outside
its container ([Running workflows](running.md#images-that-rely-on-an-entrypoint)).

`.gpu(...)` asks for a GPU. It is written as a hint, which a runner that
does not know it skips; cwltool reads it.

```python
sort.docker('quay.io/biocontainers/samtools:1.21--h50ea8bc_0')
report.docker(docker_image_id='make-report:dev').gpu(
    cuda_version_min='11.7', compute_capability='3.0', device_count_min=1,
)
```

## Resources, environment, network, time

```python
sort = (
    sort.resources(cores=4, ram=16000)
    .env_var('OMP_NUM_THREADS', '$(runtime.cores)')
    .network_access(True)
    .time_limit(3600)
)
```

- `.resources()` asks for cores and memory. `ram`, `tmpdir` and `outdir`
  are in mebibytes. `$(runtime.cores)` and `$(runtime.ram)` read what the
  runner gave, which may be more than asked for.
- The tool does not see your shell's environment variables. cwltool sets
  `HOME` and `TMPDIR`; anything else goes in `.env_var()`.
- A tool the builder writes has no network unless it asks for it: in a
  container, cwltool runs it with no network. Call `.network_access(True)`
  for a tool that downloads.
- `.time_limit(seconds)` stops the program when the time is up, and the
  step fails.

## A command line is not a shell

A CWL command line has no pipe, no redirection and no `*` expansion, and
every word is quoted. A tool that needs a shell asks for one with
`.shell_command()`, and marks the word it wants left unquoted with
`shell_quote=False`. Without `.shell_command()`, `shell_quote=False` is
ignored.

```python
first_lines = (
    CommandLineTool('first_lines', Inputs(reads=Input(cwl.file)), Outputs(head=Output.stdout()))
    .shell_command()
    .argument("bash -o pipefail -c 'gzip -dc \"$(inputs.reads.path)\" | head -n 2'", shell_quote=False)
    .stdout('head.txt')
)
```

The input `reads` has no place of its own on the command line: the
expression puts its path inside the pipeline. The pipeline runs under `bash`
with `pipefail`, so a failure anywhere in it fails the step. Without
`pipefail`, a file that is not gzipped would give an empty `head.txt` and a
step that succeeded. Any exit code other than `0` fails the step, unless
`.success_codes(...)` lists it.

## What can go wrong

| What you see | What happened | What to do |
|---|---|---|
| `ToolBuilderValidationError` from `validate()` or `write_cwl(validate=True)` | the tool is not valid CWL | read the message above it, which names the field |
| a step fails with `Output is missing expected field` | the program wrote its output outside the working folder, or under another name | write it in the working folder; check `glob` |
| a step stops before it starts, naming a missing secondary file | an input declares `secondary_files` the file does not have | give the file its index, such as `sample.bam.bai` |
| the image pull fails before the run | the image exists only on your machine | use `.docker(docker_image_id=...)` |
| a program cannot download | the tool has no network | add `.network_access(True)` |
| `error [E301]` with `--target nextflow` | the tool uses a CWL feature Sophios cannot carry to Nextflow, such as JavaScript or a shell | run on the CWL target, or write the tool with `Tool` |

## Next

You can now write workflows and the tools they run.
[Running workflows](running.md) covers the choices a run gives you.
