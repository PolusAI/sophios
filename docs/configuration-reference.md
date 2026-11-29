# Configuration reference

What may `sophios.toml` contain? Four keys, listed here with their shapes.
[Configuration](configuration.md) explains what each is for.

## Where it is read from

| Reader | File |
|---|---|
| `sophios --yaml WORKFLOW` | the first `sophios.toml` walking up from the workflow's directory; else the first walking up from the working directory |
| the REST server | the first walking up from the server's working directory |
| `config.load_config(path)` | as the command line, from `path` |
| none found | empty search paths and format rules, the shipped renamings; nothing is written |

A relative path in the file is read from the directory that holds it. The
command line reads the file on every compile; `Workflow.compile()` and
`Workflow.run()` do not.

## Keys

### `renaming_conventions`

A list of `[before, after]` pairs, applied in order to an input's name
(after `input_` is removed) before the naming conventions
compare it with an output's name (after `output_` is removed). A
configuration without the key uses the three renamings Sophios ships, shown
below, the same ones the Python API starts from; a list you write, an empty one
included, is used as given. It is a key of the file itself, not of a table,
so it goes above the first `[table]` header.

```toml
renaming_conventions = [
    ["energy_", "edr_"],
    ["structure_", "tpr_"],
    ["traj_", "trr_"],
]
```

### `[search_paths_cwl]`

A table of namespace names, each a list of directories searched recursively
for `*.cwl`. The `global` namespace is the one a step uses unless its
`wic: steps:` entry says `namespace: <name>`. A namespace whose value is not
a list is `TypeError` when the file is read.

```toml
[search_paths_cwl]
global = ["tools", "/home/you/shared/tools"]
gpu = ["gpu-tools"]
```

### `[search_paths_wic]`

The same shape, for the `.wic` files a step may call and the real-time
analyses it may declare. Every `.wic` found is indexed by stem and read only
when a workflow calls it; a path containing `_inputs` is skipped.

```toml
[search_paths_wic]
global = ["workflows"]
```

### `[inference_rules]`

A table of format identifiers, each `"break"` or `"continue"`. It applies to
the converter steps that `--insert_steps_automatically` adds: `break` stops
inference's backwards scan at an inserted step whose output carries the
format; `continue` is the default. A step you wrote sets its own rules with
`inference:` under its `wic: steps:` entry
([Edge inference](edge-inference.md)).

```toml
[inference_rules]
"edam:format_3881" = "continue"
"edam:format_3987" = "continue"
"edam:format_3878" = "break"
"edam:format_2033" = "break"
```
