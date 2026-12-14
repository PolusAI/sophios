"""Sophios command-line entry point driving `sophios.driver`, `sophios.surface`, and `sophios.runtime`."""
import argparse
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess as sub
import sys
import traceback
from typing import Any, Final

import graphviz

from . import cli, config, diagnostics, driver
from .diagnostics import Code, Diagnostic, Severity, SophiosError, explain_code, report
from .doors import legacy
from .runners import RunSettings
from .runtime import backends, local, preflight, setup, watch
from .runtime._bundle import lower_for_runtime
from .surface import infer as surface_infer, schema as surface_schema, wic

type Json = dict[str, Any]

ISSUES: Final = "https://github.com/PolusAI/sophios/issues"


def _write_schema(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(surface_schema.generate_schema_0_2_0(), indent=2), encoding="utf-8")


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
    script_wrapper: Callable[[str], str] | None = None,
) -> None:
    request = backends.RunRequest(
        workflow_name,
        Path(args.basepath),
        run,
        documents,
        beside=beside,
        script_wrapper=script_wrapper,
    )
    try:
        retval = local.run(request)
    except KeyboardInterrupt:
        sys.exit(130)
    if retval != 0:
        sys.exit(retval)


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
    conv_targets: list[Any] = []
    if raw_convs := project_config.get("converters"):
        conv_resolver = driver.CompositeResolver(
            base_dir=yaml_file.parent.resolve(),
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )
        for cref in raw_convs:
            ctarget, cds = conv_resolver.resolve(str(cref))
            if any(d.severity is Severity.ERROR for d in cds) or ctarget is None:
                raise SophiosError(cds)
            conv_targets.append(ctarget)
    infer_policy = surface_infer.InferencePolicy(
        disabled=policy.disabled,
        strict=policy.strict,
        converters=tuple(conv_targets),
    )

    yaml_stem = yaml_file.stem
    root_dir = yaml_file.parent.resolve()
    print(" starting compilation of", args.yaml)
    res = driver.compile_workflow(
        yaml_file.resolve(),
        target=args.target,
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        legacy_policy=policy,
        inference_policy=infer_policy,
        exclude_dir=basepath.resolve(),
    )
    if not res.ok or res.workflow is None:
        print("Failed to compile", args.yaml, file=sys.stderr)
        raise SophiosError(res.diagnostics)

    raw_watches = [w for wf_file in (getattr(args, "watch", None) or ()) for w in watch.load_watch_file(Path(wf_file))]
    compiled_watches = watch.compile_watches(
        raw_watches,
        default_runner=run.runner,
        root_dir=root_dir,
        resolve_relative=_is_local_run(args),
        search_dirs=[root_dir, *search_dirs],
        namespace_dirs=namespace_dirs,
    )
    print("finishing compilation of", args.yaml)
    dialect = legacy.peek_wic_dialect(yaml_file.read_text(encoding="utf-8"), path=str(yaml_file))
    print("Sophios lang_version:", dialect)

    all_notes = (
        *res.diagnostics,
        *(note for cw in compiled_watches for note in cw.notes),
    )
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
        eff_run = run
        if compiled_watches and not eff_run.outdir:
            date_time = datetime.now().strftime("%Y_%m_%d_%H.%M.%S")
            eff_outdir = str(
                basepath.resolve()
                / f"outdir_{eff_run.runner.name.partition('-')[0]}_{lowered.workflow.name}_{date_time}"
            )
            eff_run = replace(eff_run, outdir=eff_outdir)
        settings_here = setup.Settings(eff_run, root_dir, lowered.bound_inputs, check=args.check)
        prepared = backends.backend(eff_run.runner).prepare(lowered, basepath, settings_here)
        watch_prep = watch.prepare_local(
            compiled_watches,
            basepath,
            prepared.name,
            settings_here,
            outdir=eff_run.outdir,
        )
        script_wrap = (
            (lambda cmd, wp=watch_prep: watch.run_script_lines(cmd, wp))
            if eff_run.generate_run_script and watch_prep.manifest_path is not None
            else None
        )
        if prepared.documents:
            draw_after_write(prepared.documents[0])
        if args.check:
            _checked(prepared.name)
            return
        _run(args, watch_prep.run, prepared.name, beside=watch_prep.context, script_wrapper=script_wrap)
    elif args.target == "nextflow" or args.generate_cwl_workflow:
        written_prep = backends.backend(run.runner).write(lowered, basepath, run=run)
        if written_prep.documents:
            draw_after_write(written_prep.documents[0])
    else:
        print("Please specify either --generate_cwl_workflow (compile), --check or --run_local (run)")
        sys.exit(1)


if __name__ == "__main__":
    main()
