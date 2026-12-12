# Moving from the old format

After this page you will be able to tell an old `.wic` file from a current
one, turn an old file into the current language with one command, and know
what the old format did for you that you now write yourself.

Sophios still reads and runs old files. You do not have to move them today.
Move a file when you want to change it: every other page describes only the
current language.

## Tell the two apart

A current `.wic` file starts with `workflow:` or `tool:`. An old file has
neither. It starts with `steps:`, often written as a list of `- id:` entries,
and may carry a `wic:` block. This is an old file from the repository,
`docs/tutorials/multistep2.wic`:

```{literalinclude} tutorials/multistep2.wic
:language: yaml
:caption: multistep2.wic, in the old format
```

Its steps name no tool, and no step says which file it reads. The old format
found both for you, as the last section explains.

## Turn an old file into a current one

Run `sophios import` on the old file and name the file to write:

```bash
sophios import sophios/docs/tutorials/multistep2.wic -o ~/multistep2.wic
```

Without `-o`, the new file is printed instead. For `multistep2.wic` it
starts like this (an excerpt):

```yaml
workflow: multistep2
steps:
  s1_touch:
    run:
      tool: touch
      container: docker.io/library/debian:bookworm-slim
      ...
    in:
      filename: empty.txt
    out:
      file: !& s1_touch_file
  s2_append:
    run: /home/you/sophios/cwl_adapters/append.cwl
    in:
      file: !* s1_touch_file
      str: Hello
    out:
      file: !& s2_append_file
```

What changed:

- Each step has a name of its own, numbered in order: `s1_touch`,
  `s2_append`.
- Each step says what it runs. A tool the old file found by name is written
  either in full, under `run:`, or as the path where Sophios found it.
- Each connection is written: `s2_append` reads `s1_touch_file`.
- Every output of every step is an output of the workflow. Delete the ones
  you do not need.

The new file means the same as the old one: Sophios's own tests import every
old file in the repository and check that the new file reads back as the same
workflow. You can rename the steps and the connections freely afterwards.

`sophios import` also turns a CWL file (`.cwl`) or a Nextflow process
(`.nf#NAME`) into a current `.wic`;
[Converting between `.wic` and Python](converting.md) shows how.

### What the current format cannot say

A few things in old files have no place in a current file. `sophios import`
either stops and names them, or writes what the old file runs today:

| In the old file | What `sophios import` does |
|---|---|
| a step with several `implementations:` | writes the implementation the file runs with your current settings; the others are not carried. To keep a choice, give the workflow an input and `match` on it ([The keys of a match](scatter-and-conditions.md#the-keys-of-a-match)) |
| a real-time analysis (a `cwl_subinterpreter` step) | stops with `E301` naming the step; keep that workflow in the old format, or remove the step first |
| a loop over a list written in the file (`scatter` over `!ii [...]`) | stops with `E301`; make the list an input of the workflow first |
| an optional output connected to an input that needs a value | stops with `E301`; the old format failed only at run time when the value was missing, and the current format has no way to say that |

## What the old format did for you

**It found connections you left out.** For an input with no value and no
connection, Sophios looked back through the earlier steps, the most recent
first, and connected the first output of the same type (and the same file
format, when the input named one). When another output also fitted, it
printed a note with the code `E208`, because the connection was a guess. When
two inputs of one step would read the same output, it could stop with `E208`.
The current language never guesses: you write each connection, and
`sophios import` writes the ones the old format chose.

**It found a tool by its step name.** `- id: touch` ran `touch.cwl` from the
folders that `sophios.toml` lists. In the current language, `run:` names the
tool, and the ending of the name says what it is
([Steps and tools](steps-and-tools.md)).

These settings change only how old files are read, and have no effect on a
current file:

| Setting | What it did |
|---|---|
| `--inference_disable` | left out connections stay unconnected |
| `--inference_strict` | a guessed connection (`E208`) stops the compile |
| `--no_inference_naming_conventions` | names no longer break a tie between two outputs |
| `--insert_steps_automatically` | inserts a converter step between two file formats |
| `renaming_conventions` in `sophios.toml` | pairs of name parts, such as `["traj_", "trr_"]`, that count as the same name |
| `[inference_rules]` in `sophios.toml` | file formats at which the search for an inserted converter stops (`break`) or goes on (`continue`) |

## What can go wrong

| What you see | What happened | What to do |
|---|---|---|
| `error [E301]` naming a step | the step runs something Sophios cannot write as `.wic` | add `--scaffold` to get an editable `script:` in its place, then fill it in |
| `error [E207]` | an old file calls a current one | an old file may call only old files and CWL files; import the old file first |
| `note [E208]` when you run an old file | the old format guessed a connection | import the file and check the connection it wrote |

## Next

Read [Your first workflow](first-workflow.md) to see the current language
from the start, or [Words used in these pages](words.md) for what each word
means.
