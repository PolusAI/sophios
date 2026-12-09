"""Every cookbook document compiles. Inference demos that are still 0.0.1 stay in that dialect."""
from pathlib import Path

from core.helpers import REPO_ROOT
from properties.doors.harness import assert_no_proprietary_keys, validate_cwl
from sophios import diagnostics, driver
from sophios.kernel import abt

_REPO_ROOT = REPO_ROOT


def test_cookbook_001_compile_and_validate(tmp_path: Path) -> None:
    """Every cookbook workflow `.wic` compiles to standard CWL v1.2; a standalone tool fails cleanly."""
    cookbook_dir = _REPO_ROOT / "docs/cookbook"
    search_dirs = [_REPO_ROOT / "cwl_adapters", cookbook_dir]
    compiled = 0
    for wf in sorted(cookbook_dir.glob("*.wic")):
        res = driver.compile_workflow(wf, search_dirs=search_dirs, out_dir=tmp_path / wf.stem)
        if not isinstance(driver.load(wf, search_dirs=search_dirs).kernel, abt.Workflow):
            assert not res.ok and any(d.code is diagnostics.Code.E102 for d in res.diagnostics)
        else:
            assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
            assert_no_proprietary_keys(res.artifact.files)
            validate_cwl(res.root_path)
            compiled += 1
    assert compiled >= 20
