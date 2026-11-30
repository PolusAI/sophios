"""The identifiers a Sophios failure carries.

Its own module because a code is contract: a caller matches on
`SophiosErrorCode.UNDEFINED_EDGE`, suppresses it, or reads it out of a log,
without importing the reporting plumbing.

Four ranges, one enum: `wic0NN` is a document (it said something the language
does not accept) or what running it needs from the machine or a site (kind `machine`);
`api0NN` is the Python API (the document is fine, the call was not); `nf-sNNN`
is Nextflow support and `cwl-sNNN` CWL support (kind `target`: the workflow is
fine, the target cannot run it yet). One type so a caller matches on one `except`; separate
ranges so an API code does not point at the .wic reference. An `nf-sNNN` code
is retired, never reused, when the Nextflow target learns its construct, so the
range is the Nextflow target's support table. A `wic0NN` code is retired the same way (`wic014`, `wic018`, `wic022`).
"""
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class Kind(StrEnum):
    """What a reader changes when a code is reported."""

    DOCUMENT = 'document'  #: the .wic file, the Python workflow, or an imported Nextflow pipeline
    CALL = 'call'          #: the Python API call
    MACHINE = 'machine'    #: this machine or a site: what is installed, running, readable or writable
    RUN = 'run'            #: nothing in Sophios: a tool failed while it ran
    TARGET = 'target'      #: nothing in the workflow: the target cannot run it yet


@dataclass(frozen=True, slots=True)
class Explanation:
    """What a code means and what to do about it, in one line each."""

    kind: Kind
    meaning: str
    fix: str


#: What a code of each range is about, unless the code says otherwise.
_KIND_OF_RANGE: Final = {'wic': Kind.DOCUMENT, 'api': Kind.CALL, 'nf-': Kind.TARGET, 'cwl': Kind.TARGET}
_explanations: dict[str, Explanation] = {}


def _explained(code: str, meaning: str, fix: str, kind: Kind | None = None) -> str:
    """`code`, the value of a member, with what it means and what to do about it recorded for `EXPLANATIONS`."""
    _explanations[code] = Explanation(kind or _KIND_OF_RANGE[code[:3]], meaning, fix)
    return code


class SophiosErrorCode(StrEnum):
    """Stable identifiers for diagnostics, each declared with what it means and what to do about it.

    Codes are part of the contract: they can be matched on, suppressed, and
    documented, whereas message wording is free to improve.
    """

    INVALID_YAML = _explained(
        'wic001',
        'The file is not valid YAML.',
        'Correct the YAML at the position shown: an indentation, a missing `:`, or an unclosed quote or bracket.')
    NOT_A_MAPPING = _explained(
        'wic002',
        'The document is not a mapping.',
        'Make the top level a mapping, with keys such as `inputs:`, `steps:` and `outputs:`.')
    EXPECTED_MAPPING = _explained(
        'wic003',
        'A mapping was expected here, as in `steps: 3`.',
        'Write `key: value` entries at the position shown.')
    EXPECTED_SEQUENCE = _explained(
        'wic004',
        'A sequence was expected here, as in `out: 3`.',
        'Write a list at the position shown: `- item` lines, or `[a, b]`.')
    EXPECTED_SCALAR = _explained(
        'wic005',
        'A scalar was expected here, such as a mapping key that is itself a list or carries a Sophios tag.',
        'Write one name, number or string at the position shown; a tag goes on the value, as in `a: !ii b`.')
    MISSING_STEP_ID = _explained(
        'wic006',
        'A step in a sequence has no `id:`.',
        'Add `id:` with the tool or workflow the step runs, or write `steps:` as a mapping keyed by step (.wic '
        'reference §2.1).')
    EMPTY_STEP_ID = _explained(
        'wic007',
        "A step's `id:` is empty.",
        'Write the name of the tool or workflow the step runs.')
    MALFORMED_WIC_STEP_KEY = _explained(
        'wic008',
        'A `wic: steps:` key is neither `(index, name)` nor a step id.',
        "Key the entry `(index, name)` with the step's 1-based position and id, or by the id alone when no other "
        "step has it (.wic reference §7).")
    UNKNOWN_TAG = _explained(
        'wic009',
        'An unknown YAML tag; the Sophios tags are `!ii`, `!&`, `!*` and `!cwl`.',
        'Use one of the four Sophios tags, or remove the tag.')
    DUPLICATE_KEY = _explained(
        'wic010',
        'A key bound twice: an input, a step, a `wic:` key, or a second `id:`.',
        'Keep one of the two and delete the other (.wic reference §3.8).')
    UNRESOLVED_INPUT = _explained(
        'wic011',
        'An untagged input value names no workflow input.',
        'Write a literal as `!ii <value>`, or declare the name under `inputs:` (.wic reference §3.3).')
    MISSING_REQUIRED_INPUT = _explained(
        'wic012',
        'A required input gets no value, such as `!ii null` on an input that is not optional.',
        "Bind the input to a value, an edge or a workflow input, or make the tool's input optional.")
    SUBWORKFLOW_INVALID = _explained(
        'wic013',
        "A workflow or a step's process cannot be used: no steps, a tool or subworkflow not found, a CWL `Workflow` "
        "as a step, a packed `$graph` with no `main`, subworkflows that call each other in a cycle, "
        "`implementations` with none chosen, or ports only the CWL runner can read.",
        'Do what the message names: put the tool or `.wic` file on a search path of the config (`search_paths_cwl`, '
        '`search_paths_wic`), give the workflow steps, or break the cycle (.wic reference §2.3).')
    CONTAINER_ENGINE_UNAVAILABLE = _explained(
        'wic015',
        'The container engine cannot be used: not installed, not running, not yours to use, or overloaded. '
        'Checked only when a step runs in a container.',
        'Do what the message says: install the engine, start it, or give your user access to it; '
        '`--container_engine` names another engine (under `--target nextflow`, `docker` or `singularity`), and '
        'under `--target cwl` `--ignore_docker_install` skips the check; on a site, `container_engine=` names '
        'another.',
        kind=Kind.MACHINE)
    MISSING_INPUT_FILE = _explained(
        'wic016',
        'An input file or directory cannot be used: it does not exist, it is the other kind, or you may not read it. '
        'On a site, also: its path is written for a shell (`~` first, a `$VARIABLE`), or relative with no '
        '`relative_to` to read it from; or an output folder (a Directory a tool writes into and returns) is given a '
        'path, not one folder name, or in a list, as a scattered step takes them.',
        'Correct the path, create it, or make it readable; the message says where Sophios looked. On a site, copy '
        "your data there first, give a relative path's folder as `RunConfig('results').relative_to('/path')`, and "
        "give an output folder one name, such as `'masks'`.",
        kind=Kind.MACHINE)
    UNKNOWN_LANG_VERSION = _explained(
        'wic017',
        'An unknown `lang_version`.',
        'Tag the document with a version the message lists, or remove the tag.')
    MISPLACED_EDGE_DEF = _explained(
        'wic019',
        "`!&` outside a step's `out:` entry.",
        "Name the output with `!&` on the producing step's `out:` entry, and read it with `!*` (.wic reference "
        "§3.6).")
    LITERAL_TYPE_MISMATCH = _explained(
        'wic020',
        "A literal does not have the type of its input, or a scattered input's literal is not a list.",
        "Write a value of the input's type, quoting a string YAML would read as something else, and give a scattered"
        " input a list (.wic reference §3.2, §6.1).")
    DIRECTORY_NOT_WRITABLE = _explained(
        'wic021',
        'A directory Sophios writes into cannot be created or written: the base path (`autogenerated/` under '
        'the working directory unless `--basepath` or `Workflow.run(basepath=)` names another), `--outdir`, '
        "or the outputs folder of a `RunConfig` given to `Workflow.run(config=)`; on a site, its `runs=`, or the "
        'outputs folder, which must be missing in a folder that exists, or empty, no link, used by no run there that '
        'has not ended, inside no folder the run reads, and neither `runs=`, inside it nor around it.',
        'Name a directory you can write to with `--basepath` and `--outdir`; from Python, '
        '`run(basepath=...)` and `run(config=RunConfig(folder))` take another; on a site, `runs=` and '
        '`RunConfig(folder)` do.',
        kind=Kind.MACHINE)
    INCOMPATIBLE_INPUT_REFERENCE = _explained(
        'wic023',
        'A reference whose type can never feed the input it binds, such as a `string` into a `File`.',
        'Bind the input to a source of a matching type.')
    RESERVED_KEY = _explained(
        'wic024',
        'A `wic_` mapping in an input position that is not a Sophios construct.',
        'Correct the spelling to a construct of .wic reference §3.7, or rename the key.')
    UNDEFINED_EDGE = _explained(
        'wic025',
        'An edge reference with no definition before it, anywhere in the compilation.',
        "Define the name with `!&` on an earlier step's `out:` entry, or correct its spelling (.wic reference §4).")
    DUPLICATE_EDGE_DEF = _explained(
        'wic026',
        'An edge name defined twice.',
        'Give each `!&` its own name.')
    EMPTY_NAME = _explained(
        'wic027',
        'An input, `out:` entry or edge with an empty name.',
        'Write the name.')
    UNDECLARED_PORT = _explained(
        'wic028',
        "An input or output name the step's process does not declare.",
        'Use a port the tool or subworkflow declares.')
    PROGRAM_MISSING = _explained(
        'wic029',
        'A program the run calls is not installed, or cannot run on this platform.',
        'Install the program the message names, as it says; on Windows, run Sophios inside WSL.',
        kind=Kind.MACHINE)
    RECURSIVE_ALIAS = _explained(
        'wic030',
        'A YAML alias that contains itself.',
        'Remove the alias that refers back to its own anchor.')
    DUPLICATE_DOCUMENT_NAME = _explained(
        'wic031',
        'A promoted port whose `format:` uses a `$namespaces` prefix that two of its sources bind to different '
        'URIs.',
        'Bind the prefix to the same URI in both, or use another prefix in one of them (.wic reference §5.2).')
    UNKNOWN_SCATTER_PORT = _explained(
        'wic032',
        'A `scatter:` entry that is not an input of its step.',
        'Scatter over an input the step declares and binds (.wic reference §6.1).')
    UNKNOWN_WIC_KEY = _explained(
        'wic033',
        'A key the `wic:` block does not have.',
        'Use a key from .wic reference §7, or remove it.')
    MALFORMED_WIC_VALUE = _explained(
        'wic034',
        'A `wic:` value of the wrong shape.',
        'Write the value in the shape .wic reference §7 gives for its key.')
    UNSUPPORTED_CWL_VERSION = _explained(
        'wic035',
        'A `cwlVersion` other than `v1.0`, `v1.1` or `v1.2`.',
        'Declare `cwlVersion: v1.2`.')
    UNTYPED_OUTPUT = _explained(
        'wic036',
        'A workflow output with no `type:` and no producer to take it from.',
        'Give the output a `type:`, or an `outputSource:` naming the step output it comes from (.wic reference '
        '§5.2).')
    IMAGE_UNAVAILABLE = _explained(
        'wic037',
        'An image the run needs could not be pulled, loaded or imported before the run; the message quotes the '
        "engine's last line.",
        'Check the image name or source, the network and your registry login, then run again.',
        kind=Kind.MACHINE)
    STEP_INPUT_RECORD = _explained(
        'wic038',
        "CWL's step input written where Sophios does not read it: an untagged mapping of step-input fields, a "
        "malformed `!cwl {...}` record, or a list `outputSource`, `linkMerge` or `pickValue` on a workflow output.",
        'Write step-input fields as a `!cwl {...}` record (.wic reference §3.5); a workflow output names one step '
        'output.')
    POSITIONAL_OUTPUT_SOURCE = _explained(
        'wic039',
        'A positional `(index, name)` `outputSource` that names the wrong step.',
        'Use the index and id of the step the output comes from, or write `step/port` (.wic reference §5.2).')
    INFERENCE_GUESS = _explained(
        'wic043',
        'Note: inference guessed an edge, as another output also fitted the input.',
        'Draw the workflow and check the guessed edges, with `--graphviz` or `Workflow.draw()`; write the ones that '
        'are wrong with `!&` on the output and `!*` on the input (.wic reference §8). `--inference_strict` makes '
        'each guess an error.')
    REALTIME_DECLARATION = _explained(
        'wic044',
        'A real-time analysis declaration (a `cwl_subinterpreter` step) with an input that is not a literal or has '
        'the wrong shape, or whose analysis does not compile.',
        'Write each input of the step as a literal of the shape the message names, and fix the analysis it names '
        '(docs/realtime-analysis.md).')
    INVALID_NAME = _explained(
        'wic045',
        'A step id, workflow input or output, or workflow name with a character other than letters, digits, '
        '`_`, `.` and `-`, or starting with `.`.',
        'Rename it with letters, digits, `_`, `.` and `-`: the name becomes part of file names and of the names '
        'Sophios makes with `~` and `@`.')
    UNCHECKED_CUDA_FIELD = _explained(
        'wic046',
        'Note: under `--target nextflow`, a `cwltool:CUDARequirement` names a `cudaVersionMin` or '
        '`cudaComputeCapability`, which the generated pipeline does not check; it asks only for a number of GPUs.',
        'Run the pipeline where the GPUs and the container image provide that CUDA version and compute '
        'capability, or remove the field.')
    INFERENCE_DUPLICATE = _explained(
        'wic055',
        'Inference would give two inputs of one step the same output, and nothing says that is meant: the inputs '
        'are not all written and do not all declare a file format that output carries.',
        'Write the edge each input should read, with `!&` on the output and `!*` on the input (.wic reference §8); '
        'two written edges to one output are always accepted.')
    WHEN_NOT_BOOLEAN = _explained(
        'wic056',
        "Note: a step's `when` cannot give `true` or `false`: it computes a number, a string or `null`, or it is "
        'not one `$(...)` or `${...}` expression but text, which CWL refuses or evaluates to text. cwltool stops '
        'the run there, and `--target nextflow` refuses it.',
        'Write the `when` as one expression that gives a boolean: `$(inputs.count > 0)` rather than '
        '`$(inputs.count)`, and `$(inputs.ready)` rather than `inputs.ready`.')
    TOOL_REFUSED = _explained(
        'wic057',
        "A tool a step runs that cwltool refuses to make: a CWL `CommandLineTool` or `Workflow` with a field it does "
        'not have (in `hints` too), a type it does not know, a value of the wrong shape, a JavaScript expression that '
        'does not parse, or a relative file (`$include`, `$import`, a relative `location`) it cannot read. cwltool '
        'would refuse the run too.',
        'Correct what the message names, at the position it gives; `cwltool --validate` on the tool reports the '
        'same.')
    TOOL_DOCUMENT = _explained(
        'wic058',
        'A tool (`command:` or `script:`) with a line Sophios cannot write out as CWL: a second defining key, a '
        'word that needs a shell or joins a value to text, a placeholder that names no input, or a place a line '
        'writes (`baseCommand`, a `position`, a requirement, the command line of a script) that is written beside '
        'it.',
        'Correct the word, the input or the key the message points at; anything a line cannot say is CWL, written '
        'beside it (.wic reference §2.4).')
    MALFORMED_TOOL_VALUE = _explained(
        'wic059',
        "One of a tool's own keys (`command`, `script`, `inputs`, `outputs`, `docker`, `needs`) with a value of the "
        'wrong shape, as in `command: 3` or `needs: {gpus: 1}`.',
        'Write the value in the shape .wic reference §2.4 gives for its key.')
    LANG_VERSION_TOO_OLD = _explained(
        'wic060',
        'A document held to an older language version says newer syntax, as a tool (`command:` or `script:`), '
        'which is lang_version 0.2.0 syntax, or runs a document of a newer version. A `wic: lang_version:` tag '
        'holds a document and the untagged ones it runs; `--lang_version` and `compile(lang_version=)` hold an '
        'untagged root the same way.',
        'Remove the older version (the tag, `--lang_version` or `compile(lang_version=)`), or set it to the '
        'version the message names.')
    NEXTFLOW_OUTPUT_RENAMED = _explained(
        'wic061',
        'Submitting to a compute service under `target="nextflow"`: a workflow output whose name Nextflow does not '
        'keep, such as `Result`, which the pipeline would publish, and the service report, as `_Result`; or a '
        'step\'s output, named `<step>~<port>`, which a workflow that declares no output returns.',
        'Rename the output to the name the message gives, or to another that Nextflow keeps; in a workflow that '
        'declares no output, declare each output to return, under a name Nextflow keeps.')

    # --- A site (`sophios.sites`): what only a run on another computer has. ---
    SITE_UNREACHABLE = _explained(
        'wic062',
        'A site that cannot be reached or used: ssh failed, the login profile there read the script Sophios sent on '
        'its input, a command Sophios ran there failed, the site is neither macOS nor Linux, or Sophios runs on '
        'Windows itself.',
        'Run `ssh` to the site\'s host, with its user and port, in a terminal and fix what it says: a key, a `Host` in '
        '`~/.ssh/config`, or a second factor through a shared connection opened by hand. Make a login profile read '
        'no input; run Sophios inside WSL on Windows. The message quotes what ssh or the site said.',
        kind=Kind.MACHINE)
    SITE_RUNNER = _explained(
        'wic063',
        "The runner a site runs the workflow with, Toil (or cwltool, given as `runner=`) for `target='cwl'` and "
        "Nextflow for `target='nextflow'`, is not in the folder `bin=` names on the site, does not run there, or is "
        'older than the version a site runs, which the message names.',
        'Install the runner in that folder there, with the Java Nextflow runs on, or name the folder that holds it '
        'with `bin=`.',
        kind=Kind.MACHINE)
    SITE_RUN_UNKNOWN = _explained(
        'wic064',
        'A run id that names no run on the site: there is no `<runs>/<id>/run.json`, or another kind of site, a '
        '`Machine` or a `Slurm`, submitted it.',
        'Check the id, the URL and `runs=`: the line `submit()` printed, `repr(run)`, attaches to the run, with the '
        'kind of site that submitted it, which the message names.',
        kind=Kind.MACHINE)
    SITE_NEXTFLOW_CONTAINER = _explained(
        'wic065',
        "A Nextflow process with a container, on a site whose `container_engine` is neither `docker` nor "
        "`singularity`: Nextflow's pipeline runs its containers with Docker or Singularity only.",
        "Run it on a site with `container_engine='docker'` or `'singularity'`, or with `target='cwl'`.",
        kind=Kind.MACHINE)
    SITE_DEFAULT_MEMORY = _explained(
        'wic066',
        'Note: a step Toil runs on a site, or a Nextflow task on a `Slurm` site, whose tool declares no memory. Toil '
        'gives it 4 GiB there (`--defaultMemory 4Gi`), and refuses to start it on a computer with less; Nextflow asks '
        'Slurm for 4 GiB for its task (`process.memory`).',
        'Declare the memory the tool needs, `ramMin` in its `ResourceRequirement` '
        '(`CommandLineTool.resources(ram_min=...)` in Python); a site with 4 GiB or more runs it as it is.',
        kind=Kind.MACHINE)
    SITE_SLURM = _explained(
        'wic067',
        'Slurm on a site cannot run the run: one of its commands (`sbatch`, `squeue`, `sacct`, `scancel`, `sinfo`) is '
        'missing or does not answer, `sacct` included; your login profile there sends jobs to another cluster '
        '(`SBATCH_CLUSTERS`, `SLURM_CLUSTERS`), or sets an `SBATCH_ACCOUNT` the run cannot take; a partition a job of '
        'the run goes to is not there, or a step asks for a GPU and no one partition has GPUs; the run would have no '
        'time limit; or a partition, or a time, that Slurm or your `SBATCH_` settings give is in a form the setting '
        'would not take.',
        'Do what the message names: make your login profile there give the Slurm the cluster provides, ask the '
        'administrators to turn on accounting, correct your login profile there, or give the setting the message names '
        "in the config's `SlurmSettings(...)` (a partition, `time=`, `steps_time=`, `gpu_partition=`).",
        kind=Kind.MACHINE)
    STALE_STEP_KEY = _explained(
        'wic068',
        'Note: a `wic: steps:` key or `wic: graphviz: ranksame:` entry addresses no step of its workflow and is '
        'ignored.',
        'Update the key to `(index, name)` or an existing step id, or remove it.')
    AMBIGUOUS_OUTPUT_SOURCE = _explained(
        'wic069',
        "Note: a workflow output's `outputSource` names a step id that more than one step has, so it refers to the "
        'first.',
        'Write `(index, name)/port` to name which occurrence the output reads.')
    SUBWORKFLOW_NOT_INLINED = _explained(
        'wic070',
        'Note: under `--cwl_inline_subworkflows`, a subworkflow call stays a subworkflow because dissolving it would '
        'change what the workflow means.',
        'Remove the feature the message names if you want the call flattened, or leave it as a subworkflow.')

    # --- Python API. The document is valid; the call was not. ---
    INVALID_INPUT_VALUE = _explained(
        'api001',
        'A value bound to a step input that the input cannot take.',
        "Bind a port object directly, or several with `StepInput(source=[...])`; a string never names a port.")
    INVALID_STEP = _explained(
        'api002',
        'A step the workflow cannot place: a repeated step name, a link to a step outside the workflow or later in '
        'it, a workflow input with no type, or two tools that share a file stem.',
        'Do what the message names: pass `step_name=` to a reused tool, list the source step earlier, or add it to '
        'this workflow.')
    INVALID_LINK = _explained(
        'api003',
        "A link from this workflow's own output, or between ports whose types do not match.",
        "Bind the input to an earlier step's output, or to a workflow input, of a matching type.")
    INVALID_TOOL = _explained(
        'api004',
        'A CWL tool that could not be loaded or parsed.',
        'Point the step at a valid CWL CommandLineTool; the message says what is wrong with it.')
    WORKFLOW_RUN_FAILED = _explained(
        'api005',
        'A local run that did not complete: it failed, or was cancelled.',
        "Read the lines printed before the error: the failed step's messages, or that the run was stopped.",
        kind=Kind.RUN)
    NO_PYTHON_SPELLING = _explained(
        'api006',
        'A `.wic` construct the Python API has no spelling for, met by `Workflow.from_wic`.',
        'Write the workflow in the Python API in the way the message names, or keep it as a `.wic` file.')
    INVALID_INFERENCE = _explained(
        'api007',
        'An `Inference` the compiler cannot be given: a format rule other than `continue` or `break`, '
        'a renaming that is not a pair of strings, renamings with naming conventions off, '
        'or format rules with step insertion off.',
        'Do what the message names: use `continue` or `break`, write each renaming as `(before, after)`, '
        'set `naming_conventions=True` for renamings, or set `insert_steps=True` for format rules.')
    REALTIME_NOT_ASYNC = _explained(
        'api008',
        'A workflow that declares real-time analyses, given to `Workflow.run_async` or to a site '
        '(`sophios.sites`), neither of which runs them.',
        'Run it with `Workflow.run()` or `Workflow.start()`; from a coroutine, '
        '`await asyncio.to_thread(workflow.run)` keeps the event loop free.')

    # --- Nextflow support. The workflow is valid; the Nextflow target cannot run it yet. ---
    NF_SCATTERED_CALL = _explained(
        'nf-s003',
        'A `scatter` on a step that calls a nested workflow; or, under partial failure, a scatter inside a call that '
        "may be skipped over a list that may be empty, whose empty list could not be told from the skipped call's none.",
        'Scatter the tool steps inside the nested workflow, scatter outside a call partial failure may skip, or compile '
        'with `--target cwl`.')
    NF_TOLERATED_OUTPUT = _explained(
        'nf-s063',
        'Under partial failure, a tool output taken by `outputEval: $(self[0])` or `$(self[0].contents)`: cwltool '
        'fails the run when a tolerated exit wrote no file for it, which the pipeline would take for none.',
        'Collect the file without `outputEval`, run without partial failure, or compile with `--target cwl`.')
    NF_SCATTER_SHAPE = _explained(
        'nf-s055',
        'A scatter CWL does not define, which cwltool does not run either: over no input, over two or more with no '
        '`scatterMethod`, with a `scatterMethod` CWL does not have, or over an input the step does not bind or that '
        'is not typed a list, such as `Any`.',
        'Name the inputs to scatter over, each a list, and, for two or more, a `scatterMethod`: `dotproduct`, '
        '`flat_crossproduct` or `nested_crossproduct`.',
        kind=Kind.DOCUMENT)
    NF_CONDITIONAL_CALL = _explained(
        'nf-s009',
        'A `when` on a step that calls a nested workflow.',
        'Put the `when` on the tool steps inside the nested workflow.')
    NF_WHEN_SUBSET = _explained(
        'nf-s010',
        'A `when` outside the safe JavaScript subset: a `${...}` body, an operator or function the subset does '
        'not have, an ordered comparison of anything but numbers, an input the step does not bind, or a condition '
        'that is not boolean.',
        'Write the condition in the subset (docs/nextflow.md, Conditional steps), or compile with `--target cwl`.')
    NF_SKIPPED_OUTPUT = _explained(
        'nf-s013',
        'An array output of a conditional step: the none a skipped task gives is an empty list in the pipeline, '
        'which could not be told from one.',
        'Give the conditional step outputs that are not arrays, or compile with `--target cwl`.')
    NF_INPUT_WITHOUT_VALUE = _explained(
        'nf-s014',
        "A required workflow input with no value: the pipeline's parameters are written when it compiles.",
        'Give the input a value: `!ii` in the `.wic` file, or `flow.inputs.<name> = ...` in Python.')
    NF_INPUT_VALUE = _explained(
        'nf-s015',
        "A workflow input's value or a step input's default that is not of its input's type, which cwltool "
        "rejects too; a File or Directory there that the pipeline's parameters cannot hold as one path: one that "
        'names no path or location, such as a File literal of its `contents`, a File with `secondaryFiles`, one '
        'named otherwise than its path or with a field the task would not have, one at a URI of a scheme other than '
        '`file`, or a step default written by its `path`, which cwltool does not read there; or a float whose text has an exponent or is not finite, which '
        'cwltool writes otherwise; or a File or Directory in a value of another type, such as `Any` or a list of '
        'lists, which the parameters hold as text; or a source of a type that states nothing, such as `Any`, that '
        'reaches an input of a stated type, whose value the pipeline does not check as cwltool does.',
        "Give a value of the input's type, and each workflow input the type of the inputs it reaches; give the File "
        'or Directory a `location`, its own name and each secondary file as an input of its own; give each float a '
        'value from 0.0001 up to 1e16; or compile with `--target cwl`.')
    NF_CALL_INPUT = _explained(
        'nf-s016',
        "A nested workflow's input bound by anything but one source as it is (several sources, `linkMerge`, "
        '`pickValue`, `default`, `valueFrom`), or with a `default` of its own; or one the nested workflow requires '
        'bound to a source that may be none, of which cwltool makes no job.',
        'Merge, pick or default on a step inside the nested workflow, or bind the input on the calling step.')
    NF_DEFAULT = _explained(
        'nf-s017',
        "A tool input's `default` that is not a JSON value of its type, such as a File or Directory, or that holds a "
        'float whose text has an exponent or is not finite, which cwltool writes otherwise; or a list default of an '
        'input a step binds, which the pipeline would take for an empty list it is given.',
        "Give a JSON default of the input's type, each float from 0.0001 up to 1e16, or pass the value as a "
        'workflow input.')
    NF_JOIN = _explained(
        'nf-s018',
        'A step input that joins its sources in a way the target does not form: `pickValue` over one source or over '
        'a source that is or may be a list, `merge_flattened` over a source that may or may not be one, a join with '
        'no `pickValue` of a source that may be none, a `default` beside a join, a pick or a source that is or may '
        'be a list; or a join or pick that gives a list to an input that takes one value, or the reverse, which '
        'cwltool rejects too.',
        'Join the values in a tool step, or compile with `--target cwl`.')
    NF_ABSENT_OPTIONAL = _explained(
        'nf-s020',
        'An optional list workflow input with no value: the pipeline holds its none as an empty list, which '
        'could not be told from one.',
        'Give the input a value, `[]` where an empty list is meant, or compile with `--target cwl`.')
    NF_OUTPUT_WITHOUT_SOURCE = _explained(
        'nf-s026',
        'A workflow output with no `outputSource`.',
        'Name the step output it comes from.')
    NF_OUTPUT_TYPE = _explained(
        'nf-s062',
        'A workflow output of a type the pipeline does not publish as cwltool does: `Any`, a record, or a union of '
        'a float and a string; or a type its source does not give, such as `string` of a File, which cwltool '
        'rejects too.',
        'Give the output the type of what its source gives, or compile with `--target cwl`.')
    NF_EMPTY_COMMAND = _explained(
        'nf-s053',
        "A containerized tool whose command can render empty: CWL then runs the image's `CMD`, which the Nextflow"
        ' task does not.',
        'Give the tool a `baseCommand`, or an argument that is always there.')
    NF_FOREIGN_EXPRESSION = _explained(
        'nf-s056',
        'An expression written in another language, which a Nextflow pipeline does not evaluate: a CWL `$(...)` '
        'or `${...}` that is not a plain reference to an input, its `.path` or its `.basename`, or `expressionLib`.',
        'Write a plain `$(inputs.<name>)` reference, or compute the value in a tool step.')
    NF_FOREIGN_FEATURE = _explained(
        'nf-s057',
        'A field of another language that changes how a tool runs or what it makes, which the Nextflow target does '
        'not run.',
        'Remove the field, or compile with `--target cwl`.')
    NF_FOREIGN_PROCESS = _explained(
        'nf-s058',
        'A step whose tool is no command line, such as a CWL `ExpressionTool`.',
        'Write the tool as a command-line tool, or compile with `--target cwl`.')
    NF_PORT_NAMES = _explained(
        'nf-s059',
        'Two inputs, or two outputs, of one tool whose names become one Nextflow identifier.',
        'Rename one of the ports the message names.')
    NF_WRITE_THROUGH_STAGED = _explained(
        'nf-s035',
        '`stdout` or `stderr` at or inside the name a staged entry links its input under, which would write into '
        'what the input names.',
        'Write the stream under a name of its own, or make the entry `writable: true`.')
    NF_TOOL_SHAPE = _explained(
        'nf-s060',
        'A part of a tool the Nextflow target does not lower: an input of type `Any`, a record, or a File in a '
        'list of lists or a union; an enum, a record, a union, or a list of anything but strings, numbers, Files '
        'and Directories bound on the command line, or a list bound with `shellQuote: false`; a File, Directory, '
        'list or record inside text, which CWL writes as JSON; a `valueFrom` of an optional list; a NUL byte in a '
        'base command, a prefix or a written file; `ShellCommandRequirement` beside a `DockerRequirement`; an '
        'argument with no value, an output with no glob or stream, a glob that is a list, the task directory or an '
        'optional input with no default whole, an optional list output, a glob an output takes several files or the '
        'first of through a `.` or `..` segment, a trailing `/`, a folder that is a pattern or a value, a pattern in a '
        'folder with a part starting with a dot or a value, or that starts with a value or may match the files '
        'Nextflow keeps in the task directory, a value output that is not the text of a file, `loadContents` on any output but a `string` of '
        '`$(self[0].contents)`; a staged entry with no name, of no file, staging an input twice, or whose text is an '
        'optional input whole; a reference to an input staged under a name of its own, a `stdin` of one staged '
        'writable; a stream or entry name in a folder or starting with `.sophios`; an environment variable the '
        "shell cannot name, or a variable or an entry's text holding an input's path, a container with no image or named by both `dockerPull` "
        'and `dockerImageId`, `networkAccess: false`, as every task has the network, or a resource that is not a '
        'positive number or whose minimum is above its maximum.',
        'Change what the message names, or compile with `--target cwl`.')
    NF_TOOL_TEXT = _explained(
        'nf-s061',
        'Text of a tool CWL does not define, which cwltool does not run either: the `.path` or `.basename` of an '
        'input that is no File or Directory; a number or a boolean where a stream, glob, entry name or variable '
        "takes a string; a stream, entry name or glob holding an input's path, which is absolute; an absolute "
        'glob; a stream or entry name outside the task directory; two entries of one literal name; a `stdin` that '
        'is not the path of a File input; an empty `baseCommand`; or `separate: false` with no `prefix`.',
        "Write what the message names as CWL takes it: a File's or Directory's `.path` or `.basename`, a string "
        "where a name is taken, a name inside the task directory, the File input's `.path` as `stdin`, and a "
        '`prefix` beside `separate`.',
        kind=Kind.DOCUMENT)
    CWL_FOREIGN_EXPRESSION = _explained(
        'cwl-s001',
        'An expression written in another language, which a CWL document does not evaluate.',
        'Write the expression as CWL, or compile with the `--target` of its language.')
    CWL_FOREIGN_FEATURE = _explained(
        'cwl-s002',
        'A field of another language that changes how a tool runs or what it makes, which the CWL target does not '
        'run.',
        'Remove the field, or compile with the `--target` of its language.')
    CWL_FOREIGN_PROCESS = _explained(
        'cwl-s003',
        'A step whose tool is a process of another language, which a CWL runner does not run.',
        'Write the tool as CWL or `.wic`, or compile with the `--target` of its language.')
    CWL_NUMBER_WIDTH = _explained(
        'cwl-s004',
        "An edge that joins a `.cwl` tool's 32-bit `int` or `float` port with a `long` or `double` one, which "
        'cwltool does not connect, and not as one source into one unscattered step input, the one edge the CWL '
        'target converts: a workflow output, or an input with a merge, pick, default or scatter.',
        'Declare both ports of one width (a workflow output may leave out its type and take its source\'s), or '
        'bind the input to its one number source alone.')

    @property
    def is_language(self) -> bool:
        """Whether this code describes a document rather than a call: every `wic0NN` code, and an `nf-sNNN` code of
        kind `document`, a mistake in the workflow the Nextflow target is the one to read."""
        return self.startswith('wic') or self.explanation.kind is Kind.DOCUMENT

    @property
    def explanation(self) -> Explanation:
        """What this code means and what to do about it."""
        return EXPLANATIONS[self]


#: One entry per member, as it is declared. docs/error_codes.md is built from it (docs/conf.py).
EXPLANATIONS: Final[Mapping[SophiosErrorCode, Explanation]] = {
    SophiosErrorCode(code): explanation for code, explanation in _explanations.items()}
