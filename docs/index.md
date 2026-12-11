# Sophios

Sophios turns the programs you already use into a workflow that runs the same
way on your laptop, on a colleague's computer and on a cluster. You describe
each step, in Python or in a short YAML file called `.wic`: which program it
runs, what you give it, and which earlier results it reads. Sophios checks the
whole workflow before anything runs, then hands it to a runner that starts
each program in its own container.

An analysis is rarely one program. You clean the raw data; then one program
fits a model while another computes summary statistics; and a last program
puts both into a figure. Run by hand, that works today, on your machine. It
gets harder when you want to run it again on next month's data, on a
thousand files at once, or on a computer that has none of your programs
installed. That is what Sophios is for.

## What you can do with it

- Build a workflow from tools you already have: CWL tools, Nextflow
  processes, or programs you describe yourself in a few lines.
- Write it in Python or in `.wic`. The two say the same thing with the same
  words, and Sophios turns one into the other.
- Run a step once per sample, run it only when a condition holds, or choose
  which tool runs by a setting.
- Find mistakes before a run starts: a misspelled input, a value of the wrong
  type, a missing file, a container engine that is not running. Each message
  says where the mistake is and how to fix it.
- Run it with cwltool on your machine, with Toil on a cluster, or as a
  Nextflow pipeline.

## A first look

This `.wic` file writes a greeting into a file, then does two things with that
file side by side, making a shouted copy and counting its words, and finally
joins the two results into one report:

```{literalinclude} cookbook/greeting_graph.wic
:language: yaml
:caption: greeting_graph.wic
```

Each entry under `steps:` is a step, and `run:` names the tool it runs. `!&`
names what a step made, and `!*` hands it to a later step, so `greeting_file`
feeds both `shout` and `word_count`, and `combine` reads from both. Sophios
can draw the workflow:

![The greeting graph: append feeds shout and word_count, which both feed combine](cookbook/greeting_graph.wic.gv.png)

One command runs it:

```bash
sophios --yaml greeting_graph.wic --run_local
```

The run ends by naming the folder that holds `report.txt`, the shouted
greeting followed by its word count:

```text
HELLO, SOPHIOS
2 /var/lib/cwl/stg4e6c2e56-8c7a-4f2f-a1d9-499a9dce0e4f/greeting.txt
```

[Your first workflow](first-workflow.md) starts smaller, with three steps in a
line, in both forms, and the pages after it grow it into this graph.

## Where to start

| You want to | Read |
|---|---|
| Install Sophios | [Install](install.md) |
| Write and run your first workflow | [Your first workflow](first-workflow.md), then the **Write workflows** pages in order |
| Know exactly what a word means | [Words used in these pages](words.md) |
| Describe a program of your own as a tool | [Writing tools in Python](tool-builder.md) |
| Run on another runner, a cluster, or Nextflow | [Running workflows](running.md) |
| Move a file in the old `.wic` format | [Moving from the old format](old-format.md) |
| Copy a working example | [Cookbook](cookbook.md) |
| Look up a key, a flag, a function or an error code | the **Reference** pages |

<!-- pdf-end -->

## Contents

```{eval-rst}
.. include:: toctrees.inc
```
