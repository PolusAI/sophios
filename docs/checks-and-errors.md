# Checks and errors

After this page you will be able to read any message Sophios prints, tell
from its shape where the problem is, and find problems before a long run
instead of during it.

Sophios checks a workflow in four rounds, and each round stops before the
next starts: the file, then the workflow, then this machine, and only then
the run. Every problem it finds has a code, a place when there is one, and a
fix. Messages from other programs, such as the runner, are passed on as
those programs wrote them.

## Read a message

Misspell an input in `greeting.wic`, as in
[Your first workflow](first-workflow.md#when-something-goes-wrong):

```text
greeting.wic:6:18: error [E203] Unknown input 'file_name' Fix: Allowed: filename.
```

From left to right:

- `greeting.wic:6:18`: the file, the line and the column;
- `error`: how serious it is; a `note` tells you something and stops nothing;
- `[E203]`: the code;
- `Unknown input 'file_name'`: what is wrong;
- `Fix: Allowed: filename.`: what to change.

A check reports every problem it found, then prints
`Failed to compile greeting.wic` and ends with exit code 1. One mistake can
cause the next ones, so fix the first line first.

`sophios --explain` says what a code means and how to fix it:

```bash
sophios --explain E203
```

```text
E203 (type_mismatch): Port binding or literal does not match the expected type.
Fix: Provide a value or handle of a compatible type.
```

The first digit of a code says which round found it.
[Error codes](error_codes.md) lists every code.

## Where the problem is

The shape of a message tells you where to look before you read a word of
it.

**The file or the workflow.** A message that starts with a file, a line and
a column comes from reading or checking your workflow (`E1xx`, `E2xx`), or
from writing it for the [target](words.md#target) (`E3xx`). The fix is in
that file, at that line.

**This machine.** A message with a code but no place comes from checking
this machine before a run (`E4xx`). The fix is on the machine, such as a
stopped container engine or a missing file, not in the workflow:

```text
error [E401] input 'cat~file' (from the workflow, whose relative paths are read from /home/you/sophios-tutorial) names 'data.txt', which does not exist at /home/you/sophios-tutorial/data.txt: correct the path, or create the file.
error [E402] docker is installed, but `docker info` exited with status 1 (Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?): run `docker info` to see why, and start the engine if it is stopped.
```

`cat~file` is the input `file` of the step `cat`. The message says where
Sophios looked for the file;
[Inputs and values](inputs-and-values.md#where-a-relative-path-points) has
the rule.

**The run.** `ERROR` and `WARNING` lines followed by a `Failure!` line come
from the run: a program failed. Its own messages are above, under the
step's name:

```text
WARNING [job fail] exited with status: 1
WARNING [job fail] completed permanentFail
...
Failure! step 'fail' exited with status 1. Its own messages are above, under its name.
```

For the exit codes 126, 127 and 137, the `Failure!` line also says what the
code usually means. A run of a looped step can be allowed to fail without
stopping the others; [When some runs fail](partial-failures.md) shows how.

**Your Python script.** A `SophiosError` comes from the line of your script
that made the mistake, with the same codes:

```text
sophios.diagnostics.SophiosError: [E203] Unknown input port 'file_name' for step 'touch'
```

`Step`, `.bind`, `.each`, `.when`, `Tool` and `Workflow` check what they are
given at once, so the error points at the line to change. A failed run
raises `WorkflowRunError`, with the exit code. A wrong kind of argument,
such as a number where a list belongs, is Python's own `TypeError`.

**Something Sophios did not expect.** One line names the problem and
`error_<workflow>.txt`, in the folder you ran from, holds the details, with
the address to report it to. This line is not about your workflow.

## Check before you run

Two checks find problems without running anything.

Writing the workflow answers "is this workflow right?". It needs no
container engine, no images and no input files:

```bash
sophios --yaml greeting.wic --generate_cwl_workflow
```

```python
from greeting import workflow

compiled = workflow().compile()
for note in compiled.diagnostics:
    print(note)
```

In Python, `compile()` raises `SophiosError` on an error, and keeps the
notes in `compiled.diagnostics`.

`--check` also answers "would this run here?". It checks the workflow, then
everything a run would check on this machine: the container engine, the
input files, the folders Sophios writes, the programs the run calls. It
lists every problem at once, and writes, pulls and runs nothing:

```bash
sophios --yaml greeting.wic --check
```

```text
Checked greeting: nothing in the way of a local run on this machine. Nothing was written, pulled or run.
```

In Python, `Workflow.check()` does the same, for either target, and returns
the problems instead of printing them:

```python
from when import workflow

for note in workflow().check(target='nextflow'):
    print(note)
```

For `when.py` it prints nothing: the workflow can run on the Nextflow
target as it is. Run `--check` on a new machine before a long run.

## For programs: `--diagnostics json`

`--diagnostics json` prints each message as one line of JSON, with the same
keys every time:

```text
{"severity": "error", "kind": "static", "code": "E203", "slug": "type_mismatch", "message": "Unknown input 'file_name'", "fix": "Allowed: filename.", "span": {"path": "greeting.wic", "line": 6, "col": 18}}
```

A value Sophios does not know is `null`. In Python, `Diagnostic.to_dict()`
gives the same object.

## Next

[Running workflows](running.md) shows the choices a run gives you, and
[Error codes](error_codes.md) lists every code with its meaning and fix.
