"""Sophios command-line entry point driving `sophios.driver`, `sophios.surface`, and `sophios.runtime`."""
import argparse
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess as sub
import sys
import traceback
from typing import Any, Final

import graphviz
import yaml

from . import cli, config, diagnostics, driver
from .diagnostics import Code, Diagnostic, Severity, SophiosError, explain_code, report
from .doors import legacy
from .runners import RunSettings
from .runtime import backends, local, preflight, realtime, setup
from .runtime._bundle import lower_for_runtime
from .surface import schema as surface_schema, wic

type Json = dict[str, Any]

_REWRITING_FLAGS = (
    "--cwl_inline_runtag",
    "--cwl_inline_subworkflows",
    "--partial_failure_enable",
    "--docker_remove_entrypoints",
)
ISSUES: Final = "https://github.com/PolusAI/sophios/issues"


def _write_schema(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(surface_schema.generate_schema_0_2_0(), indent=2), encoding="utf-8")


def _entries(node: yaml.Node | None) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)}


def _says(node: yaml.Node | None, *values: str) -> bool:
    return isinstance(node, yaml.ScalarNode) and node.value in values


def _tags(root: yaml.Node) -> Iterator[str]:
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node.tag
        if isinstance(node, yaml.MappingNode):
            stack.extend(child for pair in node.value for child in pair)
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)


def _is_plain_cwl_workflow(path: Path) -> bool:
    try:
        root = yaml.compose(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    if root is None:
        return False
    top = _entries(root)
    if "cwlVersion" not in top or "wic" in top:
        return False
    graph = top.get("$graph")
    packed = isinstance(graph, yaml.SequenceNode) and any(
        _says(_entries(entry).get("id"), "main", "#main") and _says(_entries(entry).get("class"), "Workflow")
        for entry in graph.value
    )
    if not (_says(top.get("class"), "Workflow") or packed):
        return False
    return not any(tag.startswith("!") for tag in _tags(root))


def _draw(rootgraph: graphviz.Digraph | None, cwl_path: str, yaml_stem: str, basepath: Path) -> tuple[Diagnostic, ...]:
    if not shutil.which("dot"):
        return (
            Diagnostic(
                Severity.NOTE,
                Code.E402,
                "--graphviz needs the dot program, which is not on PATH: install Graphviz "
                "(conda install -c conda-forge graphviz); the workflow is compiled without the drawing.",
            ),
        )
    if rootgraph is not None:
        dot_file = basepath / f"{yaml_stem}.wic.gv"
        rootgraph.save(str(dot_file))
        sub.run(["dot", "-Tpng", "-o", f"{dot_file}.png", str(dot_file)], check=False)

    svg_file = basepath / f"{yaml_stem}.svg"
    print_dot = [sys.executable, "-m", "cwltool", "--print-dot", cwl_path]
    dot_source = sub.run(print_dot, capture_output=True, check=False).stdout
    sub.run(["dot", "-Tsvg", "-o", str(svg_file)], input=dot_source, capture_output=True, check=False)
    return ()


def _is_local_run(args: argparse.Namespace) -> bool:
    return bool(args.run_local or args.generate_run_script or args.check)


def _checked(name: Path | str) -> None:
    print(f"Checked {name}: nothing in the way of a local run on this machine. Nothing was written, pulled or run.")


def _run(
    args: argparse.Namespace,
    run: RunSettings,
    workflow_name: str,
    documents: tuple[str, ...] | None = None,
    beside: AbstractContextManager[None] = nullcontext(),
) -> None:
    request = backends.RunRequest(workflow_name, Path(args.basepath), run, documents, beside=beside)
    try:
        retval = local.run(request)
    except KeyboardInterrupt:
        sys.exit(130)
    if retval != 0:
        sys.exit(retval)


def _pass_through(args: argparse.Namespace, run: RunSettings) -> None:
    rewriting = [flag for flag in _REWRITING_FLAGS if getattr(args, flag[2:])]
    if rewriting:
        cli.parser.error(
            f"{rewriting[0]} rewrites the CWL Sophios compiles; with --allow_raw_cwl, "
            f"{args.yaml} is a CWL workflow and is used as it is"
        )
    workflow = Path(args.yaml).absolute()
    job = (str(Path(args.inputs_file).absolute()),) if args.inputs_file else ()
    if args.graphviz:
        Path(args.basepath).mkdir(parents=True, exist_ok=True)
        report(_draw(None, str(workflow), workflow.stem, Path(args.basepath)), args.diagnostics)
    if _is_local_run(args):
        extra = setup.inputs_job(args.inputs_file, "--inputs_file")
        jobs = (extra,) if extra else ()
        preflight.ready(
            [workflow],
            run,
            jobs,
            containers=lambda: backends.CwltoolBackend().needs([workflow], jobs).containers,
            pulling=not args.check,
        )
        if args.check:
            _checked(workflow)
            return
        Path(args.basepath).mkdir(parents=True, exist_ok=True)
        _run(args, run, workflow.stem, documents=(str(workflow), *job))
    elif args.generate_cwl_workflow:
        print(f"{args.yaml} is a CWL workflow; with --allow_raw_cwl it is used as it is, and nothing is written")
    else:
        print("Please specify either --generate_cwl_workflow (compile), --check or --run_local (run)")
        sys.exit(1)


def _report_crash(error: Exception, stem: str) -> None:
    trace = "".join(traceback.format_exception(error))
    path = Path(f"error_{stem}.txt")
    try:
        path.write_text(trace, encoding="utf-8")
        where = f"is in {path}"
    except OSError:
        print(trace, file=sys.stderr)
        where = "is above"
    print(
        f"Sophios stopped on an unexpected {type(error).__name__}: {error}. The traceback {where}; if this "
        f"line does not say what to change, please report it at {ISSUES} with the traceback.",
        file=sys.stderr,
    )


def _search_paths_from_config(project_config: Json) -> tuple[list[Path], dict[str, list[Path]]]:
    ns_dirs: dict[str, list[Path]] = {}
    flat: list[Path] = []
    for section in ("search_paths_cwl", "search_paths_wic"):
        raw_sec = project_config.get(section) or {}
        if isinstance(raw_sec, dict):
            for ns, paths in raw_sec.items():
                if isinstance(paths, list):
                    for raw_p in paths:
                        p = Path(str(raw_p))
                        if p.is_dir():
                            ns_dirs.setdefault(str(ns), []).append(p)
                            if ns == "global":
                                flat.append(p)
    return flat, ns_dirs


def _run_import_command(argv: list[str]) -> None:
    args = cli.import_parser.parse_args(argv)
    src_ref = args.source
    file_part, hash_mark, fragment = src_ref.partition("#")
    src_path = Path(file_part)
    project_config = config.load_config(src_path if src_path.exists() else None)
    search_dirs, namespace_dirs = _search_paths_from_config(project_config)
    base_dir = Path.cwd()
    if src_path.exists():
        base_dir = src_path.resolve().parent
        src_ref = f"{src_path.name}{hash_mark}{fragment}"

    try:
        loaded = driver.load(
            src_ref,
            base_dir=base_dir,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )
        if unwritable := realtime.unwritable(loaded.declarations):
            raise SophiosError(unwritable)
        doc, ds = wic.to_wic_doc(loaded.kernel, scaffold=bool(args.scaffold))
        if ds or doc is None:
            raise SophiosError(ds)
        rendered = wic.write_wic(doc)
        if not args.output:
            sys.stdout.write(rendered)
            return
        out_path = Path(args.output)
        if out_path.is_dir() or not out_path.suffix:
            out_path = out_path / f"{loaded.name}.wic"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    except SophiosError as err:
        report(err.diagnostics, args.diagnostics)
        sys.exit(1)


def main() -> None:
    """CLI entry point supporting `sophios import ...` and `sophios --yaml ...`."""
    if len(sys.argv) > 1 and sys.argv[1] == "import":
        _run_import_command(sys.argv[2:])
        return

    args, unknown_args = cli.parser.parse_known_args()
    cli.validate_target_args(args)
    cli.validate_container_engine(args)
    cli.validate_success_code_range(args)
    try:
        _main(args, unknown_args)
    except SophiosError as err:
        report(err.diagnostics, args.diagnostics)
        sys.exit(1)
    except Exception as err:  # noqa: BLE001 — top-level CLI crash recorder
        _report_crash(err, Path(args.yaml).stem if args.yaml else "sophios")
        sys.exit(1)


def _main(args: argparse.Namespace, unknown_args: list[str]) -> None:
    if unknown_args and args.passthrough_flags != "yes":
        cli.parser.error(
            f"unrecognized arguments: {' '.join(unknown_args)}. Flags for the runner need --passthrough_flags yes"
        )
    if unknown_args and not (args.run_local or args.generate_run_script):
        cli.parser.error(
            f"{' '.join(unknown_args)} would go to the runner, which this command does not run. "
            "Add --run_local or --generate_run_script, or remove them"
        )

    if not args.yaml and not (args.generate_schemas or args.explain):
        cli.parser.error("the following arguments are required: --yaml")

    if args.explain:
        meaning, fix = explain_code(args.explain)
        print(f"{args.explain} ({args.explain.slug}): {meaning}")
        print(f"Fix: {fix}")
        sys.exit(0)

    if args.generate_schemas:
        schema_path = Path(args.basepath) / "schemas" / "wic.json"
        _write_schema(schema_path)
        print(f"Finished generating schemas in {schema_path}. Exiting.")
        sys.exit(0)

    yaml_file = Path(args.yaml)
    if not yaml_file.is_file():
        cli.parser.error(f"no workflow file at {args.yaml}")
    if args.inputs_file and not Path(args.inputs_file).is_file():
        cli.parser.error(f"no inputs file at {args.inputs_file}")
    if args.check and args.graphviz:
        cli.parser.error(
            "--graphviz writes drawings and --check writes nothing: draw with --generate_cwl_workflow --graphviz"
        )

    run = cli.run_settings_from_args(args, unknown_args)
    if args.allow_raw_cwl and _is_plain_cwl_workflow(yaml_file):
        if args.target == "cwl":
            _pass_through(args, run)
            return
        print(
            f"--allow_raw_cwl: --target {args.target} does not take a plain CWL workflow as it is, so {args.yaml} "
            "is compiled as a Sophios document",
            file=sys.stderr,
        )

    basepath = Path(args.basepath)
    if (prob := preflight.unwritable(basepath, "the compiled workflow", "give --basepath a directory you can write to")) is not None:
        raise SophiosError([prob])

    project_config = config.load_config(yaml_file)
    search_dirs, namespace_dirs = _search_paths_from_config(project_config)
    compile_settings, graph_settings = cli.settings_from_args(args)
    format_rules = tuple((str(fmt), str(rule)) for fmt, rule in (project_config.get("inference_rules") or {}).items())
    policy = replace(
        compile_settings.legacy_policy,
        renaming_conventions=tuple(config.renamings_of(project_config)),
        format_rules=format_rules,
    )

    yaml_stem = yaml_file.stem
    root_dir = yaml_file.parent.resolve()
    print(" starting compilation of", args.yaml)
    sidecar: list[object] = []
    res = driver.compile_workflow(
        yaml_file.resolve(),
        target=args.target,
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        legacy_policy=policy,
        exclude_dir=basepath.resolve(),
        sidecar=sidecar,
    )
    if not res.ok or res.workflow is None:
        print("Failed to compile", args.yaml, file=sys.stderr)
        raise SophiosError(res.diagnostics)

    analyses = realtime.for_run(
        run,
        tuple(sidecar),
        search_dirs=[root_dir, *search_dirs],
        namespace_dirs=namespace_dirs,
        legacy_policy=policy,
        running=_is_local_run(args) and not args.check,
    )
    print("finishing compilation of", args.yaml)
    dialect = legacy.peek_wic_dialect(yaml_file.read_text(encoding="utf-8"), path=str(yaml_file))
    print("Sophios lang_version:", dialect)

    all_notes = (*res.diagnostics, *(note for analysis in analyses for note in analysis.diagnostics))
    report(all_notes, args.diagnostics)

    lowered = lower_for_runtime(
        res.workflow,
        target=args.target,
        root_dir=root_dir,
        resolve_relative=_is_local_run(args),
        inline_cwl=bool(args.cwl_inline_runtag),
        container_engine=run.runner.container_engine,
        notes=res.diagnostics,
    )

    drawing_graph = (
        driver.draw_workflow(
            res.workflow,
            options=driver.options_from_settings(graph_settings, background=None),
            name=args.yaml,
        )
        if args.graphviz
        else None
    )

    def draw_after_write(cwl_root: Path) -> None:
        if args.graphviz:
            report(_draw(drawing_graph, str(cwl_root), yaml_stem, basepath), args.diagnostics)

    if _is_local_run(args):
        settings_here = setup.Settings(run, root_dir, lowered.bound_inputs, check=args.check)
        prepared = backends.backend(run.runner).prepare(lowered, basepath, settings_here)
        beside = realtime.prepare(analyses, basepath, prepared.name, settings_here, {})
        if prepared.documents:
            draw_after_write(prepared.documents[0])
        if args.check:
            _checked(prepared.name)
            return
        _run(args, beside.run, prepared.name, beside=beside.context)
    elif args.target == "nextflow" or args.generate_cwl_workflow:
        written_prep = backends.backend(run.runner).write(lowered, basepath, run=run)
        realtime.write(analyses, basepath, lowered.workflow.name, root_dir)
        if written_prep.documents:
            draw_after_write(written_prep.documents[0])
    else:
        print("Please specify either --generate_cwl_workflow (compile), --check or --run_local (run)")
        sys.exit(1)


if __name__ == "__main__":
    main()
