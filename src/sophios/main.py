"""Sophios command-line entry point driving `sophios.driver`, `sophios.surface`, and `sophios.runtime`."""
import argparse
from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess as sub
import sys
import tempfile
import traceback
from typing import Any, Final

import graphviz

from . import cli, config, driver
from .diagnostics import Code, Diagnostic, Severity, SophiosError, explain_code, report
from .doors.protocols import cwl_secret_ports, workflow_secrets
from .kernel import abt
from .runners import Cwltool, RunSettings
from .runtime import backends, local, preflight, setup, watch
from .runtime._bundle import PreparedLowered, lower_for_runtime, read_inputs_yaml
from .surface import infer as surface_infer, schema as surface_schema, wic

type Json = dict[str, Any]

ISSUES: Final = "https://github.com/PolusAI/sophios/issues"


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


def _compile_source(
    wf_file: Path,
    *,
    target: str,
    infer_mode: str = "auto",
) -> tuple[driver.CompileResult, list[Path], dict[str, list[Path]]]:
    project_config = config.load_config(wf_file)
    search_dirs, namespace_dirs = config.search_paths_from_config(project_config)
    conv_targets: list[Any] = []
    if raw_convs := project_config.get("converters"):
        resolver = driver.CompositeResolver(
            base_dir=wf_file.parent.resolve(),
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )
        for cref in raw_convs:
            ctarget, cds = resolver.resolve(str(cref))
            if any(d.severity is Severity.ERROR for d in cds) or ctarget is None:
                raise SophiosError(cds)
            conv_targets.append(ctarget)
    infer_policy = surface_infer.InferencePolicy(
        disabled=infer_mode == "off",
        strict=infer_mode == "strict",
        converters=tuple(conv_targets),
    )
    res = driver.compile_workflow(
        wf_file.resolve(),
        target=target,
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        inference_policy=infer_policy,
    )
    if not res.ok or res.workflow is None:
        raise SophiosError(res.diagnostics)
    return res, search_dirs, namespace_dirs


def _require_files(workflow: str, inputs_file: str = "") -> Path:
    wf_file = Path(workflow)
    if not wf_file.is_file():
        cli.parser.error(f"no workflow file at {workflow}")
    if inputs_file and not Path(inputs_file).is_file():
        cli.parser.error(f"no inputs file at {inputs_file}")
    return wf_file


def _ensure_writable(directory: Path, what: str, flag: str) -> None:
    if (prob := preflight.unwritable(directory, what, f"give {flag} a directory you can write to")) is not None:
        raise SophiosError([prob])


def _lower(
    res: driver.CompileResult,
    *,
    target: str,
    root_dir: Path,
    inputs_file: str,
    resolve_relative: bool,
    inline: bool,
    engine: str,
    local_host: bool = False,
) -> PreparedLowered:
    assert res.workflow is not None
    nf_inputs = read_inputs_yaml(inputs_file) if (target == "nextflow" and inputs_file) else None
    nf_inputs_dir = Path(inputs_file).parent if nf_inputs is not None else None
    return lower_for_runtime(
        res.workflow,
        target=target,
        inputs=nf_inputs,
        root_dir=root_dir,
        inputs_root_dir=nf_inputs_dir,
        resolve_relative=resolve_relative,
        inline_cwl=inline,
        container_engine=engine,
        local_host=local_host,
        notes=res.diagnostics,
    )


def _draw(rootgraph: graphviz.Digraph, cwl_path: Path | None, stem: str, out_dir: Path) -> tuple[Diagnostic, ...]:
    out_dir.mkdir(parents=True, exist_ok=True)
    dot_file = out_dir / f"{stem}.wic.gv"
    rootgraph.save(str(dot_file))
    if not shutil.which("dot"):
        return (
            Diagnostic(
                Severity.NOTE,
                Code.E402,
                "`sophios draw` wrote the .gv file, but rendering .png/.svg needs dot on PATH: "
                "install Graphviz (conda install -c conda-forge graphviz).",
            ),
        )
    png_proc = sub.run(["dot", "-Tpng", "-o", f"{dot_file}.png", str(dot_file)],
                       capture_output=True, text=True, check=False)
    if png_proc.returncode != 0:
        err_text = (png_proc.stderr or png_proc.stdout or f"exit status {png_proc.returncode}").strip()
        raise SophiosError.error(
            Code.E402,
            f"Graphviz `dot` failed to render {dot_file}.png: {err_text}",
            "Check your Graphviz installation and that the output directory is writable.",
        )
    if cwl_path is not None:
        svg_file = out_dir / f"{stem}.svg"
        cwl_dot = sub.run([sys.executable, "-m", "cwltool", "--print-dot", str(cwl_path)],
                          capture_output=True, check=False)
        if cwl_dot.returncode == 0 and cwl_dot.stdout:
            sub.run(["dot", "-Tsvg", "-o", str(svg_file)], input=cwl_dot.stdout, capture_output=True, check=False)
    return ()


def _cmd_explain(args: argparse.Namespace) -> None:
    meaning, fix = explain_code(args.code)
    print(f"{args.code} ({args.code.slug}): {meaning}")
    print(f"Fix: {fix}")


def _cmd_schema(args: argparse.Namespace) -> None:
    rendered = json.dumps(surface_schema.generate_schema_0_2_0(), indent=2)
    if args.out == "-":
        sys.stdout.write(rendered + "\n")
        return
    out_path = Path(args.out) if args.out else Path(cli.DEFAULT_BASEPATH) / "schemas" / "wic.json"
    if out_path.is_dir() or not out_path.suffix:
        out_path = out_path / "wic.json"
    _ensure_writable(out_path.parent, "the JSON Schema", "-o/--out")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Wrote schema to {out_path}")


def _cmd_import(args: argparse.Namespace) -> None:
    src_ref = args.source
    file_part, hash_mark, fragment = src_ref.partition("#")
    src_path = Path(file_part)
    search_dirs, namespace_dirs = config.resolve_search_paths(src_path if src_path.exists() else None)
    base_dir = Path.cwd()
    if src_path.exists():
        base_dir = src_path.resolve().parent
        src_ref = f"{src_path.name}{hash_mark}{fragment}"
    loaded = driver.load(src_ref, base_dir=base_dir, search_dirs=search_dirs, namespace_dirs=namespace_dirs)
    doc, ds = wic.to_wic_doc(loaded.kernel, scaffold=bool(args.scaffold))
    if ds or doc is None:
        raise SophiosError(ds)
    rendered = wic.write_wic(doc)
    if not args.out:
        sys.stdout.write(rendered)
        return
    out_path = Path(args.out)
    if out_path.is_dir() or not out_path.suffix:
        out_path = out_path / f"{loaded.name}.wic"
    _ensure_writable(out_path.parent, "the imported .wic file", "-o/--out")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")


def _cmd_draw(args: argparse.Namespace) -> None:
    wf_file = _require_files(args.workflow)
    out_dir = Path(args.out)
    _ensure_writable(out_dir, "workflow drawings", "-o/--out")
    search_dirs, namespace_dirs = config.resolve_search_paths(wf_file)
    loaded = driver.load(
        wf_file.name, base_dir=wf_file.parent.resolve(), search_dirs=search_dirs, namespace_dirs=namespace_dirs
    )
    if not isinstance(loaded.kernel, abt.Workflow):
        raise SophiosError.error(
            Code.E102, f"Expected workflow document, got tool {loaded.name!r}", "Pass a `workflow:` file to `sophios draw`."
        )
    wf = loaded.kernel
    report(loaded.notes, args.diagnostics)
    graph = driver.draw_workflow(wf, options=cli.graph_options_from_args(args), name=args.workflow)
    lowered: PreparedLowered | None = None
    if shutil.which("dot"):
        try:
            lowered = lower_for_runtime(
                wf, target="cwl", root_dir=wf_file.parent.resolve(),
                resolve_relative=False, inline_cwl=False, container_engine="docker",
            )
        except SophiosError:
            lowered = None
    if lowered is None:
        report(_draw(graph, None, wf_file.stem, out_dir), args.diagnostics)
        return
    with tempfile.TemporaryDirectory(prefix="sophios-draw-") as scratch:
        written = backends.backend(Cwltool()).write(lowered, Path(scratch), run=RunSettings(Cwltool()))
        cwl_root = written.documents[0] if written.documents else None
        report(_draw(graph, cwl_root, wf_file.stem, out_dir), args.diagnostics)


def _cmd_compile(args: argparse.Namespace) -> None:
    wf_file = _require_files(args.workflow, args.inputs)
    out_dir = Path(args.out)
    _ensure_writable(out_dir, "the compiled workflow", "-o/--out")
    run = cli.run_settings_from_args(args, [])
    res, _, _ = _compile_source(wf_file, target=args.target, infer_mode=args.infer)
    report(res.diagnostics, args.diagnostics)
    lowered = _lower(
        res, target=args.target, root_dir=wf_file.parent.resolve(), inputs_file=args.inputs,
        resolve_relative=True, inline=bool(args.inline), engine=run.runner.container_engine,
    )
    backends.backend(run.runner).write(lowered, out_dir, run=run)


def _cmd_execute(args: argparse.Namespace, passthrough: list[str], *, check: bool) -> None:
    wf_file = _require_files(args.workflow, args.inputs)
    basepath = Path(getattr(args, "basepath", cli.DEFAULT_BASEPATH))
    if not check:
        _ensure_writable(basepath, "the compiled workflow", "--basepath")
    run = cli.run_settings_from_args(args, passthrough)
    res, search_dirs, namespace_dirs = _compile_source(wf_file, target=args.target, infer_mode=args.infer)
    root_dir = wf_file.parent.resolve()
    raw_watches = [w for wf_path in args.watch for w in watch.load_watch_file(Path(wf_path))]
    compiled_watches = watch.compile_watches(
        raw_watches, default_runner=run.runner, root_dir=root_dir,
        resolve_relative=True, local_host=True,
        search_dirs=[root_dir, *search_dirs], namespace_dirs=namespace_dirs,
    )
    report((*res.diagnostics, *(note for cw in compiled_watches for note in cw.notes)), args.diagnostics)
    lowered = _lower(
        res, target=args.target, root_dir=root_dir, inputs_file=args.inputs,
        resolve_relative=True, inline=bool(getattr(args, "inline", False)), engine=run.runner.container_engine,
        local_host=True,
    )
    eff_run = run
    if compiled_watches and not eff_run.outdir:
        stamp = datetime.now().strftime("%Y_%m_%d_%H.%M.%S")
        eff_outdir = str(basepath.resolve() /
                         f"outdir_{eff_run.runner.name.partition('-')[0]}_{lowered.workflow.name}_{stamp}")
        eff_run = replace(eff_run, outdir=eff_outdir)
    settings_here = setup.Settings(eff_run, root_dir, lowered.bound_inputs, check=check)
    if args.target == "cwl":
        req_secrets = cwl_secret_ports(lowered.workflow)
        if req_secrets and not eff_run.script_only:
            backends.check_cwl_secrets(req_secrets, os.environ)
    else:
        req_secrets = tuple((name, name) for name in sorted(workflow_secrets(lowered.workflow)))
    prepared = backends.backend(eff_run.runner).prepare(lowered, basepath, settings_here)
    watch_prep = watch.prepare_local(compiled_watches, basepath, prepared.name, settings_here, outdir=eff_run.outdir)
    if check:
        print(f"Checked {prepared.name}: nothing in the way of a local run on this machine. Nothing was written, pulled or run.")
        return
    script_wrap = (
        (lambda cmd, wp=watch_prep: watch.run_script_lines(cmd, wp))
        if eff_run.script_only and watch_prep.manifest_path is not None
        else None
    )
    request = backends.RunRequest(
        prepared.name,
        basepath,
        watch_prep.run,
        beside=watch_prep.context,
        script_wrapper=script_wrap,
        secrets=req_secrets,
    )
    try:
        retval = local.run(request)
    except KeyboardInterrupt:
        sys.exit(130)
    if retval != 0:
        sys.exit(retval)


def main() -> None:
    """CLI entry point for `sophios <command> ...`."""
    args, passthrough = cli.parse_argv()
    diag_fmt = getattr(args, "diagnostics", "text")
    try:
        match args.command:
            case "explain":
                _cmd_explain(args)
            case "schema":
                _cmd_schema(args)
            case "import":
                _cmd_import(args)
            case "draw":
                _cmd_draw(args)
            case "compile":
                _cmd_compile(args)
            case "check":
                _cmd_execute(args, passthrough, check=True)
            case "run":
                _cmd_execute(args, passthrough, check=False)
    except SophiosError as err:
        report(err.diagnostics, diag_fmt)
        sys.exit(1)
    except Exception as err:  # noqa: BLE001 — top-level CLI crash recorder
        stem = Path(getattr(args, "workflow", "") or getattr(args, "source", "") or "sophios").stem
        _report_crash(err, stem)
        sys.exit(1)


if __name__ == "__main__":
    main()
