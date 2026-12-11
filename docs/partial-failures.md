# Partial failures

When a step runs over a hundred samples and one of them fails, the whole
workflow stops, and the ninety-nine good results go with it. This page shows
you how to keep going instead: a step that says `on_failure: tolerate` turns
a run that fails into a result that is absent, and the steps after it work
on what is there. You need [scatter](scatter-and-conditions.md) to follow
it.

## An example

`test_rand_fail.wic`, one of the examples in `docs/tutorials/` of the
Sophios checkout, runs a tool that fails on purpose:

```{literalinclude} tutorials/test_rand_fail.wic
:language: yaml
:caption: test_rand_fail.wic
```

```{literalinclude} tutorials/fail.wic
:language: yaml
:caption: fail.wic
```

Read it as three steps. `array_float` makes a list of eleven numbers, from
0.9 to 1.0. `fail` runs the tool in `fail.wic` once per number, and that
tool exits with status 1 with the probability it is given. So nearly every
one of the eleven runs fails, which is the point: it stands in for a loop
over a hundred real samples, a few of which are bad. Then `echo` prints
what each run that succeeded wrote.

```bash
sophios --yaml docs/tutorials/test_rand_fail.wic --run_local
```

The run ends with `Success!`, and `output_test_rand_fail.json` lists what
`echo` printed: one file per run of `fail` that succeeded, and none for the
others. Without `on_failure: tolerate` the same workflow stops at the first
run of `fail` that exits 1.

## What `on_failure` means

`on_failure: tolerate` sits on the step, beside `run:`. A run of the step
that exits with status 1 gives no result instead of failing the workflow.
Name the exit codes yourself when the tool uses others:

```yaml
    on_failure:
      tolerate: [1, 2]
```

Only those exit codes are forgiven. A run that exits with any other code, or
that exits 0 but does not write the outputs it declares, still fails the
workflow. Give a tool's real failure codes; a code that means a crash should
stay a failure.

Each output of a tolerated step is optional: `String` becomes `Opt(String)`,
present when the run succeeded and absent when it did not. Under `each:` the
step's outputs are lists of optional values, one per item, in the order of
the items, so you can tell which item failed.

## Using what is left

A later step that loops over those results says `drop_nulls: true` in its
`each:` block, as `echo` does above, and runs once for each result that is
there. To act on a single optional result, `match:` on it: the `Some` case
runs a tool with the value, and the `Null` case runs another, or nothing.

A step that waits on a tolerated step with `after:` runs whether that step
succeeded or not.

## In Python

The same step in Python passes `tolerate=` when the step is made:

```python
fail = Step("fail", rand_fail, tolerate=True).each(with_probability=array_float.outputs.array)
fail = Step("fail", rand_fail, tolerate=[1, 2]).each(with_probability=array_float.outputs.array)
echo = Step("echo", echo_tool).each(message=fail.outputs.failout, drop_nulls=True)
```

`tolerate=True` is `on_failure: tolerate`, and a list of codes is
`on_failure: {tolerate: [...]}`.

## What it is not

`on_failure` does not retry a run, and does not make a workflow succeed that
produced nothing: a workflow whose every run failed ends with empty
outputs. The runner's output (`output_<workflow>.json`) shows what was
kept. On the CWL target, a tolerated step runs a tool directly; a step that
runs a sub-workflow, or a CWL tool Sophios keeps as it is, cannot be
tolerated there and is refused with `E303` when the workflow is compiled.

## Recap

`on_failure: tolerate` on a step forgives the exit codes you name, makes the
step's outputs optional, and lets the run go on past the runs that failed.
`drop_nulls: true` in a later `each:` skips what is absent.
