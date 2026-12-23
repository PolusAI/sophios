"""Weekly compile-cost and scatter-scaling benchmarks (`python tests/core/benchmarks.py`)."""
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Final

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.test_setup import load_test_registry, workflow_paths

from sophios import driver
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, read, stdout, types
from sophios.surface import wic


@dataclass(frozen=True, slots=True)
class Case:
    """One timed benchmark case and why it is tracked."""

    name: str
    rationale: str
    run: Callable[[], object]


def _compile_corpus_file(path: Path) -> None:
    registry = load_test_registry()
    doc, _ = wic.parse_wic(path.read_text(encoding="utf-8"), path=str(path))
    if isinstance(doc, wic.ToolWicDoc):
        Tool.load(path, search_dirs=registry.search_dirs, namespace_dirs=registry.namespace_dirs)
        return
    driver.compile_workflow(
        path,
        target="cwl",
        search_dirs=registry.search_dirs,
        namespace_dirs=registry.namespace_dirs,
    )


def _build_deep_nesting(depth: int) -> Workflow:
    inp = Inputs(msg=types.String(default="hello"))
    echo = Tool(
        "echo_leaf",
        inputs=Inputs(text=types.String),
        outputs=Outputs(out=read(stdout)),
        command=["echo", "{text}"],
    )
    leaf = Step("leaf", echo).bind(text=inp.msg)
    curr = Workflow("level_0", inputs=inp, steps=[leaf], outputs=Outputs(out=leaf.outputs.out))
    for level in range(1, depth + 1):
        outer_in = Inputs(msg=types.String(default="hello"))
        call = Step(f"call_{level}", curr).bind(msg=outer_in.msg)
        curr = Workflow(f"level_{level}", inputs=outer_in, steps=[call], outputs=Outputs(out=call.outputs.out))
    return curr


def _compile_wide_inference() -> None:
    lines = ["workflow: wide", "steps:"]
    for idx in range(100):
        lines.append(f"  s{idx}: {{run: std/echo, in: {{message: item_{idx}}}}}")
    wf, diags = driver.CompositeResolver().resolve_wic_text("\n".join(lines) + "\n", virtual_name="wide.wic")
    assert wf is not None and not diags
    driver.compile_workflow(wf, target="cwl")  # type: ignore[arg-type]


_CORPUS: Final = sorted(path for paths in workflow_paths().values() for path in paths.values())
_SCATTER: Final = Path(__file__).with_name("scattering_scaling.wic")


def _parse_corpus() -> None:
    for path in _CORPUS:
        wic.parse_wic(path.read_text(encoding="utf-8"), path=str(path))


def _run_scatter(runner: str, size: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        job = Path(tmp) / "job.yml"
        job.write_text(f"maxval: {size}\n", encoding="utf-8")
        subprocess.run(
            [sys.executable, "-m", "sophios.main", "run",
                str(_SCATTER), "-q", "--runner", runner, "-i", str(job), "--basepath", tmp],
            cwd=tmp,
            check=True,
            capture_output=True,
        )


CASES: Final[tuple[Case, ...]] = (
    tuple(
        Case(
            f"corpus/{path.parent.name}/{path.name}",
            "Corpus workflow compiled against the discovered tool and workflow registry.",
            run=partial(_compile_corpus_file, path),
        )
        for path in _CORPUS
    )
    + (
        Case(
            "deep_nesting",
            "Workflow nested 15 levels deep to track subworkflow elaboration and CWL emission cost.",
            run=lambda: _build_deep_nesting(15).compile(target="cwl"),
        ),
        Case(
            "wide_inference",
            "100-step 0.2.0 workflow exercising elaboration and backward edge-inference scanning.",
            run=_compile_wide_inference,
        ),
        Case(
            "parse_only",
            "Surface YAML parsing across the corpus without elaboration or lowering.",
            run=_parse_corpus,
        ),
    )
    + tuple(
        Case(
            f"scatter/{runner}/{size}",
            "Scatter execution scaling over 200 and 2000 elements.",
            run=partial(_run_scatter, runner, size),
        )
        for runner in ("cwltool", "toil-cwl-runner")
        for size in (200, 2000)
    )
)


def main() -> int:
    """Time every benchmark case and print a Markdown table; return 1 if any case raised."""
    load_test_registry()
    print("| case | seconds |")
    print("|---|---:|")
    corpus_total = 0.0
    all_total = 0.0
    failed = 0
    for case in CASES:
        start = time.perf_counter()
        try:
            case.run()
            elapsed_seconds = time.perf_counter() - start
            elapsed = f"{elapsed_seconds:.3f}"
        except Exception as exc:  # noqa: BLE001
            elapsed_seconds = time.perf_counter() - start
            elapsed = f"error: {type(exc).__name__}"
            failed += 1
        all_total += elapsed_seconds
        if case.name.startswith("corpus/"):
            corpus_total += elapsed_seconds
        print(f"| {case.name} | {elapsed} |")
    print(f"| corpus (total) | {corpus_total:.3f} |")
    print(f"| all cases (total) | {all_total:.3f} |")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
