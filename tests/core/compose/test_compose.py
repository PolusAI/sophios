"""One 0.2.0 workflow calling native, CWL, and Nextflow steps."""
from pathlib import Path

import pytest

from sophios import diagnostics, driver
from sophios.doors.nextflow import has_nextflow_jvm
from sophios.kernel import abt, statics, types

_DIR = Path(__file__).parent
_SHARED = _DIR.parents[1] / "shared"
_SEARCH = (_SHARED / "cwl", _SHARED / "nf", _DIR)
_NF = [
    pytest.mark.nextflow,
    pytest.mark.skipif(not has_nextflow_jvm(), reason="Nextflow 26 JVM required"),
]


def _compile(name: str, target: str) -> driver.CompileResult:
    return driver.compile_workflow(_DIR / f"{name}.wic", target=target, search_dirs=_SEARCH)


def _call_target(expr: abt.Expr) -> abt.Task | abt.Workflow | None:
    """What `expr` calls, under any guard or loop; None when it calls nothing (a step's output read by name)."""
    if isinstance(expr, abt.CallExpr):
        return expr.target
    if isinstance(expr, (abt.GuardExpr, abt.MapExpr)):
        return _call_target(expr.body)
    return None


def _names(wf: abt.Workflow) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for binding in wf.bindings:
        target = _call_target(binding.expr)
        if isinstance(target, abt.OpaqueTask):
            found.add(("OpaqueTask", target.dialect))
        elif target is not None:
            found.add((type(target).__name__, target.name))
    return found


@pytest.mark.fast
@pytest.mark.parametrize(
    "name",
    [
        "when_foreign",
        "scatter_child",
        "folder",
        pytest.param("leaves", marks=_NF),
        pytest.param("nests", marks=_NF),
    ],
)
def test_compose(name: str) -> None:
    """Leaves and the native rows compile. A parent of both foreign workflows compiles to CWL; Nextflow refuses it."""
    if name == "leaves":
        res = _compile(name, "nextflow")
        assert res.ok and res.workflow is not None, res.diagnostics
        assert _names(res.workflow) == {("ExecTask", "echo"), ("ExecTask", "clt_a"), ("ScriptTask", "SAY")}
        return
    if name == "nests":
        cwl = _compile(name, "cwl")
        nf = _compile(name, "nextflow")
        assert cwl.ok and cwl.workflow is not None, cwl.diagnostics
        assert _names(cwl.workflow) == {
            ("Workflow", "child_native"),
            ("OpaqueTask", "cwl"),
            ("Workflow", "pipe_a"),
        }
        assert any(d.code is diagnostics.Code.E301 for d in nf.diagnostics)
        return
    res = _compile(name, "cwl")
    assert res.ok and res.workflow is not None, res.diagnostics
    if name == "when_foreign":
        assert isinstance(res.workflow.bindings[0].expr, abt.GuardExpr)
        assert isinstance(_call_target(res.workflow.bindings[0].expr), abt.ExecTask)
    elif name == "scatter_child":
        assert isinstance(res.workflow.bindings[0].expr, abt.MapExpr)
        assert isinstance(_call_target(res.workflow.bindings[0].expr), abt.Workflow)
    else:
        checked = statics.check_workflow(res.workflow)
        assert isinstance(checked.output_types["out"], types.DirT)
