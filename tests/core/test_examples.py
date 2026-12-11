"""Corpus compilation, CWL validation, and workflow execution checks across `search_paths_wic`."""
import argparse
from collections import Counter
from dataclasses import replace
import io
import json
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from sophios import cli, diagnostics, driver, runners
from sophios.api.python import Workflow
from sophios.doors import legacy
from sophios.doors.protocols import Artifact
from sophios.kernel import abt
from sophios.runners import RunSettings
from sophios.runtime import backends, local, realtime, setup
from sophios.runtime._bundle import inline_cwl_artifact, lower_for_runtime, write_cwl_bundle
from sophios.surface import syntax

from .helpers import import_python_file
from .test_setup import CorpusRegistry, corpus_config, corpus_registry, python_workflow_paths, workflow_paths

__all__ = ["corpus_registry"]

yml_paths = workflow_paths()

config_ci: dict[str, list[str]] = {}
for yml_dir in (d for dirs in corpus_config()["search_paths_wic"].values() for d in dirs):
    config_ci_json = Path(yml_dir) / "config_ci.json"
    if config_ci_json.exists():
        lines = config_ci_json.read_text(encoding="utf-8").splitlines()
        cleaned = "\n".join(line for line in lines if not line.strip().startswith("//"))
        for key, values in json.loads(cleaned).items():
            config_ci.setdefault(key, []).extend(values)

refused: list[str] = config_ci.get("refused", [])
yml_paths_tuples = [
    (name, path)
    for paths in yml_paths.values()
    for name, path in paths.items()
    if name not in refused
]
large_workflows: list[str] = config_ci.get("large_workflows", [])


def _is_workflow_document(yml_path: Path) -> bool:
    """Return True iff `yml_path` is a `0.2.0` or `0.0.1` workflow (not a `tool:` or empty fragment)."""
    raw, diags = syntax.parse_yaml(yml_path.read_text(encoding="utf-8"), path=str(yml_path))
    if diags:
        return True
    if not isinstance(raw, dict) or "tool" in raw or "command" in raw or "script" in raw:
        return False
    wic_meta = raw.get("wic")
    has_impls = isinstance(wic_meta, dict) and "implementations" in wic_meta
    return bool(raw.get("steps")) or "workflow" in raw or has_impls


yml_paths_tuples_not_large = [
    (s, p) for s, p in yml_paths_tuples if s not in large_workflows and _is_workflow_document(p)
]

fragments: list[str] = config_ci.get("fragments", [])
intensive: list[str] = config_ci.get("intensive", [])
run_partial_failures: list[str] = config_ci.get("run_partial_failures", [])

yml_paths_tuples_weekly = [(s, p) for s, p in yml_paths_tuples if s in intensive]
yml_paths_tuples_on_push = [
    (s, p)
    for s, p in yml_paths_tuples
    if s not in fragments and s not in intensive and s not in run_partial_failures
]
yml_paths_partial_failure = [(s, p) for s, p in yml_paths_tuples if s in run_partial_failures]

PYTHON_WORKFLOWS: Final = [pytest.param(path, id=path.name) for path in python_workflow_paths()]

CHECKED: Final = [
    *(pytest.param(s, p, id=s) for s, p in yml_paths_tuples_not_large),
    *(pytest.param(s, p, id=f"weekly_corpus-{s}") for s, p in yml_paths_tuples if s in large_workflows),
]

INLINE_FORMS: Final = [
    pytest.param("flat", ["--cwl_inline_subworkflows"], id="flat"),
    pytest.param("embedded", ["--cwl_inline_runtag"], id="embedded"),
    pytest.param("flat_embedded", ["--cwl_inline_subworkflows", "--cwl_inline_runtag"], id="flat_embedded"),
]

WEEKLY_INLINE_FORMS: Final = [form for form in INLINE_FORMS if form.id == "flat_embedded"]

INLINE_CASES: Final = [
    pytest.param(name, path, *form.values, id=f"{name}-{form.id}")
    for name, path in yml_paths_tuples_on_push
    for form in INLINE_FORMS
]

_RESIDUE_KEYS: Final = ("wic", "wic_inline_input", "wic_alias", "wic_anchor", "wic_raw_cwl")
_TOOL_ONLY_BOUNDARY_FIELDS: Final = ("inputBinding",)
_EMBEDDED_FORBIDDEN_FIELDS: Final = ("$namespaces", "$schemas", "cwlVersion")


def _load_python_workflow(path: Path) -> Workflow:
    module = import_python_file(f"corpus_{path.stem}", path)
    wf = module.workflow()
    assert isinstance(wf, Workflow)
    return wf


def _policy_for(args: argparse.Namespace, registry: CorpusRegistry) -> legacy.InferencePolicy:
    compile_settings, _ = cli.settings_from_args(args)
    return replace(
        compile_settings.legacy_policy,
        renaming_conventions=registry.legacy_policy.renaming_conventions,
        format_rules=registry.legacy_policy.format_rules,
    )


def _is_includer_fragment(diags: tuple[diagnostics.Diagnostic, ...]) -> bool:
    errors = [d for d in diags if d.severity is diagnostics.Severity.ERROR]
    return bool(errors) and all(d.code in (diagnostics.Code.E201, diagnostics.Code.E204) for d in errors)


def _compile_corpus_workflow(
    yml_path_str: str,
    yml_path: Path,
    registry: CorpusRegistry,
    args: argparse.Namespace | None = None,
) -> tuple[driver.CompileResult, tuple[object, ...]]:
    parsed_args = args or cli.get_args(str(yml_path))
    sidecar: list[object] = []
    result = driver.compile_workflow(
        yml_path,
        target="cwl",
        search_dirs=registry.search_dirs,
        namespace_dirs=registry.namespace_dirs,
        legacy_policy=_policy_for(parsed_args, registry),
        sidecar=sidecar,
    )
    if not result.ok:
        if _is_includer_fragment(result.diagnostics):
            pytest.skip(f"{yml_path_str} consumes unbound inputs/edges from an includer")
        raise diagnostics.SophiosError(result.diagnostics)
    return result, tuple(sidecar)


def _tolerate_all_steps(wf: abt.Workflow, codes: frozenset[int]) -> abt.Workflow:
    new_bindings: list[abt.Binding] = []
    for b in wf.bindings:
        expr = b.expr
        if isinstance(expr, abt.CallExpr):
            if isinstance(expr.target, abt.Workflow):
                expr = abt.CallExpr(_tolerate_all_steps(expr.target, codes), expr.args)
            else:
                expr = abt.TolerateExpr(codes, expr)
        new_bindings.append(abt.Binding(b.var, expr, b.meta))
    return replace(wf, bindings=tuple(new_bindings))


def run_workflows(
    yml_path_str: str,
    yml_path: Path,
    cwl_runner: str,
    args: argparse.Namespace,
    registry: CorpusRegistry,
    *,
    basepath: str = "autogenerated",
    docker_pull_only: bool = False,
) -> None:
    """Compile, stage, and locally execute one corpus workflow under `cwl_runner`."""
    Path(basepath).mkdir(parents=True, exist_ok=True)
    result, _sidecar = _compile_corpus_workflow(yml_path_str, yml_path, registry, args=args)
    assert result.workflow is not None
    run = cli.run_settings_from_args(argparse.Namespace(**vars(args) | {"cwl_runner": cwl_runner}), [])
    backend = backends.backend(run.runner)
    root = Path(args.yaml).parent.resolve()
    wf = result.workflow
    if args.partial_failure_enable:
        low, high = args.partial_failure_success_codes_range
        tolerate = frozenset(set(args.partial_failure_success_codes) | set(range(low, high)))
        if tolerate:
            wf = _tolerate_all_steps(wf, tolerate)
    lowered = lower_for_runtime(
        wf,
        target="cwl",
        inline_cwl=bool(args.cwl_inline_subworkflows or args.cwl_inline_runtag),
        root_dir=root,
    )
    prepared = backend.prepare(
        lowered,
        Path(basepath),
        setup.Settings(run, root, lowered.bound_inputs, pull=docker_pull_only),
    )
    if docker_pull_only:
        return
    retval = local.run(backends.RunRequest(prepared.name, Path(basepath), RunSettings(run.runner)))
    assert retval == 0, retval


@pytest.mark.cwl_corpus
@pytest.mark.skip_pypi_ci
@pytest.mark.slow
@pytest.mark.parametrize("yml_path_str, yml_path", yml_paths_tuples_on_push + yml_paths_partial_failure)
def test_run_workflows_on_push(
    yml_path_str: str,
    yml_path: Path,
    cwl_runner: str,
    corpus_registry: CorpusRegistry,
) -> None:
    """Execute every non-fragment, non-intensive corpus workflow locally."""
    flags = ["--partial_failure_enable"] if yml_path_str in run_partial_failures else []
    run_workflows(yml_path_str, yml_path, cwl_runner, cli.get_args(str(yml_path), flags), corpus_registry)


@pytest.mark.cwl_corpus
@pytest.mark.parametrize("path", PYTHON_WORKFLOWS)
def test_corpus_python_workflow_compiles(path: Path, corpus_registry: CorpusRegistry) -> None:
    """Each discovered Python workflow compiles cleanly to CWL."""
    del corpus_registry
    _load_python_workflow(path).compile()


@pytest.mark.cwl_corpus
@pytest.mark.skip_pypi_ci
@pytest.mark.slow
@pytest.mark.parametrize("path", PYTHON_WORKFLOWS)
def test_run_workflows_on_push_from_python(
    path: Path,
    cwl_runner: str,
    corpus_registry: CorpusRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each discovered Python workflow runs cleanly via `Workflow.run`."""
    del corpus_registry
    monkeypatch.chdir(tmp_path)
    _load_python_workflow(path).run(runner=runners.named("cwl", cwl_runner)())


@pytest.mark.cwl_corpus
@pytest.mark.slow
@pytest.mark.parametrize("yml_path_str, yml_path, form, flags", INLINE_CASES)
def test_run_inlined_workflows_on_push(
    yml_path_str: str,
    yml_path: Path,
    form: str,
    flags: list[str],
    cwl_runner: str,
    corpus_registry: CorpusRegistry,
) -> None:
    """Execute corpus workflows across `flat`, `embedded`, and `flat_embedded` inline forms."""
    args = cli.get_args(str(yml_path), flags)
    run_workflows(yml_path_str, yml_path, cwl_runner, args, corpus_registry, basepath=f"autogenerated/inline_{form}")


@pytest.mark.cwl_corpus
@pytest.mark.slow
@pytest.mark.parametrize("yml_path_str, yml_path", yml_paths_tuples_weekly)
def test_run_workflows_weekly(
    yml_path_str: str,
    yml_path: Path,
    cwl_runner: str,
    corpus_registry: CorpusRegistry,
) -> None:
    """Execute every intensive weekly workflow."""
    run_workflows(yml_path_str, yml_path, cwl_runner, cli.get_args(str(yml_path)), corpus_registry)


@pytest.mark.cwl_corpus
@pytest.mark.slow
@pytest.mark.parametrize("form, flags", WEEKLY_INLINE_FORMS)
@pytest.mark.parametrize("yml_path_str, yml_path", yml_paths_tuples_weekly)
def test_run_inlined_workflows_weekly(
    yml_path_str: str,
    yml_path: Path,
    form: str,
    flags: list[str],
    cwl_runner: str,
    corpus_registry: CorpusRegistry,
) -> None:
    """Execute intensive weekly workflows in `flat_embedded` form."""
    args = cli.get_args(str(yml_path), flags)
    run_workflows(yml_path_str, yml_path, cwl_runner, args, corpus_registry, basepath=f"autogenerated/inline_{form}")


@pytest.mark.cwl_corpus
@pytest.mark.parametrize("yml_path_str, yml_path", yml_paths_tuples_on_push)
def test_cwl_docker_extract(yml_path_str: str, yml_path: Path, corpus_registry: CorpusRegistry) -> None:
    """Pull container images for every on-push corpus workflow."""
    run_workflows(yml_path_str, yml_path, "cwltool", cli.get_args(
        str(yml_path)), corpus_registry, docker_pull_only=True)


def _check_residue(artifact: Artifact) -> None:
    for rel_name, text in artifact.files.items():
        if not rel_name.endswith(".cwl"):
            continue
        doc = yaml.safe_load(text)
        serialized = json.dumps(doc, default=str)
        for word in _RESIDUE_KEYS:
            assert f'"{word}"' not in serialized, f"{rel_name} emits Sophios residue key {word}"
        if isinstance(doc, dict) and doc.get("class") == "Workflow":
            inputs = doc.get("inputs") or {}
            items = inputs.values() if isinstance(inputs, dict) else inputs
            for declared in items:
                for field in _TOOL_ONLY_BOUNDARY_FIELDS:
                    assert not isinstance(declared, dict) or field not in declared, f"{rel_name} leaks {field}"

    def check_embedded(node: Any, depth: int = 0, path: str = "root") -> None:
        if not isinstance(node, dict):
            return
        if depth > 0:
            for field in _EMBEDDED_FORBIDDEN_FIELDS:
                assert field not in node, f"{path} embedded process retains document-level {field}"
            assert '"$include"' not in json.dumps(node, default=str), f"{path} embedded process retains $include"
        steps = node.get("steps") or {}
        step_iter = steps.items() if isinstance(steps, dict) else ((s.get("id"), s) for s in steps)
        for sid, step in step_iter:
            if isinstance(step, dict):
                check_embedded(step.get("run"), depth + 1, f"{path}/{sid}")

    embedded_doc, _ = inline_cwl_artifact(artifact)
    check_embedded(embedded_doc)


@pytest.mark.cwl_corpus
@pytest.mark.parametrize("yml_path_str, yml_path", CHECKED)
def test_corpus_compiles_clean_in_every_form(
    yml_path_str: str,
    yml_path: Path,
    corpus_registry: CorpusRegistry,
) -> None:
    """Every corpus workflow compiles without Sophios residue in nested, flat, and embedded CWL forms."""
    result, sidecar = _compile_corpus_workflow(yml_path_str, yml_path, corpus_registry)
    assert result.artifact is not None
    _check_residue(result.artifact)
    for analysis in realtime.compile_analyses(
        sidecar,
        search_dirs=corpus_registry.search_dirs,
        namespace_dirs=corpus_registry.namespace_dirs,
        legacy_policy=corpus_registry.legacy_policy,
    ):
        root_doc = analysis.lowered.artifact.files[analysis.lowered.artifact.root_file]
        parsed_doc = yaml.safe_load(root_doc)
        assert parsed_doc.get("steps"), analysis.declaration.analysis


def _validate_cwl(path: Path) -> int:
    import cwltool.main

    out = io.StringIO()
    err = io.StringIO()
    return int(cwltool.main.main(["--validate", str(path)], stdout=out, stderr=err))


def _tool_defaults(path: Path) -> Counter[tuple[str, str, Any, Any]]:
    from cwltool.context import LoadingContext
    from cwltool.load_tool import load_tool
    from cwltool.workflow import default_make_tool

    found: Counter[tuple[str, str, Any, Any]] = Counter()

    def walk(process: Any) -> None:
        for step in getattr(process, "steps", []):
            tool = step.embedded_tool
            if tool.tool["class"] != "Workflow":
                network, _ = tool.get_requirement("NetworkAccess")
                listing, _ = tool.get_requirement("LoadListingRequirement")
                found[
                    (
                        tool.tool["class"],
                        str(tool.tool.get("baseCommand")),
                        network and network.get("networkAccess"),
                        listing and listing.get("loadListing"),
                    )
                ] += 1
            walk(tool)

    walk(load_tool(str(path), LoadingContext({"construct_tool_object": default_make_tool})))
    return found


@pytest.mark.cwl_corpus
@pytest.mark.needs_cwltool
@pytest.mark.parametrize("yml_path_str, yml_path", CHECKED)
def test_corpus_validates_in_cwltool_in_every_form(
    yml_path_str: str,
    yml_path: Path,
    tmp_path: Path,
    corpus_registry: CorpusRegistry,
) -> None:
    """`cwltool --validate` accepts nested, flat, embedded, and flat_embedded CWL outputs and preserves v1.0 defaults."""
    result, _sidecar = _compile_corpus_workflow(yml_path_str, yml_path, corpus_registry)
    assert result.workflow is not None
    wf = result.workflow
    nested_root = write_cwl_bundle(lower_for_runtime(wf, target="cwl"), tmp_path / "nested")
    embedded_root = write_cwl_bundle(lower_for_runtime(wf, target="cwl", inline_cwl=True), tmp_path / "embedded")
    assert _validate_cwl(nested_root) == 0, (yml_path_str, "nested")
    assert _validate_cwl(embedded_root) == 0, (yml_path_str, "embedded")
    if yml_path_str not in large_workflows:
        assert _tool_defaults(embedded_root) == _tool_defaults(nested_root)
