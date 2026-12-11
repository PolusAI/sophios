# Writing tools in Python

After this page you will be able to describe a program of your own as a
[tool](words.md#tool), in Python or in `.wic`, run it as a step of a
workflow, and save it as a `.wic` file that any workflow can run.

Most programs you want to run, your own scripts above all, have no tool file
yet. You only need the command you would type yourself.

## A tool from a command line

Start from the command you would type to count the words in a file:

```bash
wc -w greeting.txt > counts.txt
```

It runs a program, `wc -w`, on one file, and saves what the program prints
into `counts.txt`. Here is that command as a tool, used in a workflow that
first writes the greeting. Save it as `count_words.py` in the folder you
made in [Your first workflow](first-workflow.md):

```{literalinclude} ../examples/scripts/count_words.py
:language: python
:caption: count_words.py
```

Run it:

```bash
python count_words.py
```

The run ends with `Success!` and the folder of results. Its `counts.txt`
reads `2`, then the path `wc` was given. The script also wrote
`word_count.wic`, the same tool as a file:

```yaml
tool: word_count
container: debian:bookworm-slim
stdout: counts.txt
inputs:
  text: File
outputs:
  counts: File = stdout
command: wc -w {text}
```

## What it means

The tool is the `word_count` object. Read it one part at a time, with the
line of `word_count.wic` that says the same:

| Python | `.wic` | Meaning |
|---|---|---|
| `Tool('word_count', ...)` | `tool: word_count` | the tool's name |
| `inputs=types.Inputs(text=types.File)` | `inputs:` `text: File` | one [input](words.md#input), `text`, a file |
| `outputs=types.Outputs(counts=types.Output(types.File, types.stdout))` | `outputs:` `counts: File = stdout` | one [output](words.md#output), `counts`: the file standard output is saved to |
| `container='debian:bookworm-slim'` | `container: debian:bookworm-slim` | the container image the program runs in |
| `command=['wc', '-w', wc_inputs.text]` | `command: wc -w {text}` | the command line; the input goes where it stands |
| `stdout='counts.txt'` | `stdout: counts.txt` | the name of the file standard output is saved to |

In the workflow, `Step('word_count', word_count)` makes a
[step](words.md#step) that runs the tool, exactly as for a tool loaded from
a file, and `.bind(text=append.outputs.file)` gives it the file `append`
wrote.

A `.wic` workflow runs the saved tool by its name without the ending:
`run: word_count` finds `word_count.wic` beside the workflow
([Steps and tools](steps-and-tools.md)). In Python, `Tool.load('word_count.wic')`
reads it back.

### Inputs

`types.Inputs` declares each input by name and type. A bare type is an input
the step must be given. A type with `default=` has a value when the step
gives none. `Opt(...)` is an input that may be left out. An excerpt:

```python
from sophios.api.python.types import Bool, File, Inputs, List, Opt, String

inp = Inputs(
    reads=File,
    tags=List(String),
    label=Opt(String),
    quiet=Bool(default=False),
    bams=List(File),
)
```

The same inputs in `.wic`:

```yaml
inputs:
  reads: File
  tags: List(String)
  label: Opt(String)
  quiet: Bool = false
  bams: List(File)
```

The types are `Bool`, `Int`, `Float`, `String`, `File`, `Dir` and `Any`,
and the types built from them: `List(...)`, `Opt(...)`, `Map(...)` and
`Record(...)`. [Types and records](types-and-records.md) describes each.

### The command

`command=` is a list of words. A string is a word as it is. An input is its
value. An input that may be absent, a list, or a yes-or-no switch says how
it reaches the command line, with one of three words (an excerpt, with the
inputs above):

```python
command = [
    'wc', '-w',
    inp.quiet.flag('--quiet'),                        # --quiet, only when quiet is true
    inp.label.opt('--label'),                         # --label and the value, only when label is given
    inp.tags.repeat('--tag'),                         # --tag and the item, once per item
    inp.bams.repeat(lambda b: [b.nameroot, b.nameext]),  # two words per item, from parts of its name
    inp.reads,
]
```

The same command in `.wic`:

```yaml
command: 'wc -w {quiet: --quiet} {label: --label {label}} {tags: --tag {tags}} {bams: {bams.nameroot} {bams.nameext}} {reads}'
```

Inside `{...}`, the input's own name means the value, or the one item of a
list. `inp.names.repeat()` with no words gives each item alone.

The last line of the Python command uses a
[function of the item](words.md#a-function-of-the-item): Sophios calls it
once, when it builds the tool, with a placeholder for one item, and what it
returns becomes part of the command. The function receives the item by
position, so the name of its parameter does not matter.

### Outputs

An output has one type and one source. The source says where the value comes
from when the program ends:

| Python | `.wic` | The value |
|---|---|---|
| `Output(File, stdout)` | `File = stdout` | the file standard output is saved to |
| `Output(File, stderr)` | `File = stderr` | the file standard error is saved to |
| `Output(File, glob('*.bam'))` | `File = glob("*.bam")` | the file in the working folder whose name matches |
| `Output(File, path('out/cfg.json'))` | `File = path("out/cfg.json")` | the file at that path in the working folder |
| `Output(String, text(stdout))` | `String = text(stdout)` | the text the program printed |
| `Output(String, text('note.txt'))` | `String = text("note.txt")` | the text of a file the program wrote |

`stdout`, `stderr`, `glob`, `path` and `text` are in
`sophios.api.python.types`. An output takes exactly one source, so it cannot
be given two by mistake.

### More of a tool

`Tool` takes the other keys of a `.wic` tool file as keyword arguments:

- `script=` and `interp=` run a script instead of a command line;
- `entrypoint=` runs the image's own program, with the words you give;
- `env=` sets environment variables;
- `needs=types.Needs(...)` asks for cores, memory or a GPU;
- `stage=` puts an input in the working folder under its own name;
- `stdin=` gives an input to the program on standard input.

The [`.wic` reference](wic-reference.md) describes each key.

## What can go wrong

Sophios checks a tool on the line that makes it, and stops with a code and
the reason:

| What you wrote | What you see | What to do |
|---|---|---|
| `inp.label.repeat('--x')` on an input that is not a list | `[E203] .repeat() requires List(T), got Opt(String)` | use `.opt` for an input that may be absent, `.repeat` for a list |
| `inp.reads.opt('--x')` on an input that is always given | `[E203] .opt() requires Opt(T), got File` | write the input itself, `inp.reads` |
| a list or an optional input placed bare in `command=` | `[E203] Type mismatch in task.t.tags: ...` | say how it reaches the command: `.repeat(...)` or `.opt(...)` |
| an input of another `Inputs(...)` in `command=` | `[E201] Unbound name 'z'` | use the handles of the `Inputs` you gave the tool |
| `Output(File)` with no source | `TypeError ... missing 1 required positional argument: 'source'` | add the source: `stdout`, `glob(...)`, and so on |
| `.bind(read=...)` for an input named `reads` | `[E203] Unknown input port 'read' for step 's'` | use the input's name as the tool declares it |

## Next

A program whose tool needs something `.wic` cannot say, such as a CWL
expression, is written as CWL: [The CWL you still need](cwl-you-still-need.md)
covers the rules such a tool must follow. To run what you built, see
[Running workflows](running.md).
