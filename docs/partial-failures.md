# Partial failures

After this page you will be able to let a [loop](words.md#loop-each) keep
going when some of its runs fail, and give the results that did come back to
the next step.

When a step runs over a hundred samples and one of them fails, the whole
workflow stops, and the ninety-nine good results are lost with it. A step
that says `on_failure: tolerate` turns a failed run into a missing result
instead, and the steps after it work on what is there.

## An example

This workflow, `test_rand_fail.wic` in the `docs/tutorials/` folder of the
Sophios checkout, runs a tool that fails on purpose:

```{literalinclude} tutorials/test_rand_fail.wic
:language: yaml
:caption: test_rand_fail.wic
```

The tool it loops over, `fail.wic`, exits with an error with the
probability it is given:

```{literalinclude} tutorials/fail.wic
:language: yaml
:caption: fail.wic
```

The same workflow in Python, as an excerpt (`ADAPTERS` is the checkout's
`cwl_adapters/` folder and `TUTORIALS` its `docs/tutorials/` folder):

```python
numbers = Step('array_float', Tool.load(ADAPTERS / 'array_float.cwl'))
numbers = numbers.bind(minval=0.9, maxval=1.0, step=0.01, decimal_places=2)
fail = Step('fail', Tool.load(TUTORIALS / 'fail.wic'), tolerate=True).each(with_probability=numbers.outputs.array)
echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).each(message=fail.outputs.failout, drop_nulls=True)
flow = Workflow('test_rand_fail', steps=[numbers, fail, echo])
```

Run it from the checkout:

```bash
sophios --yaml docs/tutorials/test_rand_fail.wic --run_local
```

The workflow has three steps. `array_float` makes a list of eleven numbers,
from 0.9 to 1.0. `fail` runs once per number, and each run fails with that
probability, so nearly every run fails. It stands in for a loop over a
hundred real samples, a few of which are bad. `echo` prints what each run
that succeeded wrote.

The run ends with `Success!`. `output_test_rand_fail.json` lists what `echo`
printed: one file for each run of `fail` that succeeded, and nothing for the
others. Without `on_failure: tolerate`, the same workflow stops at the first
run of `fail` that fails.

## What it means

**`on_failure: tolerate`** sits on the step, beside `run:`. In Python it is
`tolerate=True`, given when the step is made. A run of the step that exits
with status 1 gives no result instead of failing the workflow. When the
program uses other exit codes for an expected failure, name them:

```yaml
    on_failure:
      tolerate: [1, 2]
```

In Python this is `tolerate=[1, 2]`. Only the codes you name are forgiven.
A run that exits with any other code still fails the workflow, and so does
a run that exits 0 but does not write the outputs it declares. Name only the
codes that mean "this sample did not work"; a code that means a crash should
stay a failure.

**Each output becomes optional.** A `String` output becomes `Opt(String)`:
present when the run succeeded, absent when it did not. Under `each:`, the
step's outputs are lists of optional values, one per item, in the order of
the items, so you can tell which item failed.

**Using what is left.** A later step that loops over those results says
`drop_nulls: true` in its `each:` block (`drop_nulls=True` in Python), as
`echo` does above, and runs once for each result that is there. To act on
one optional result, use a [match](words.md#match): the `Some` case runs a
tool with the value, and the `Null` case runs another, or nothing.

A step that waits on a tolerated step with `after:` runs whether that step
succeeded or not.

**What it does not do.** `on_failure` does not run a failed step again. A
workflow whose every run failed still ends with `Success!` and empty
outputs, as the example above often does. Read `output_<workflow>.json` to
see what was kept.

## What can go wrong

| What you see | What happened | What to do |
|---|---|---|
| `error [E303] ... supports Tolerate only on direct portable ExecTask/ScriptTask calls` | the tolerated step runs a whole workflow, or a CWL tool Sophios runs as it is written | tolerate the failing step inside the workflow, or write the tool in `.wic` ([Writing tools in Python](tool-builder.md)) |
| the run still stops at a failed step | the program exited with a code you did not name | add the code to `tolerate: [...]` |
| `[E203] Cannot coerce ...` on the step after the tolerated one | it expects a value, and the output may be absent | add `drop_nulls: true` to its loop, or match on the value |

## Next

[Loops, conditions and matches](scatter-and-conditions.md) covers loops and
matches in full. [Checks and errors](checks-and-errors.md) shows how to read
a failed run.
