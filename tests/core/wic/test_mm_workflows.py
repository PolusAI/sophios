"""The five native mm-workflows entry points and their transitive dependencies."""
from pathlib import Path
from unittest.mock import patch

import pytest

from properties.doors.harness import assert_no_proprietary_keys, checkouts_root, validate_cwl
from sophios import driver
from sophios.doors import legacy


@pytest.mark.cwl_corpus
@pytest.mark.parametrize("entry", [
    "docking/load_trained_molgan.wic", "docking/molgan.wic",
    "gromacs/modeling.wic", "gromacs/tutorial.wic", "gromacs/nmr.wic",
])
def test_native_mm_workflow(entry: str, tmp_path: Path) -> None:
    mm = checkouts_root() / "mm-workflows"
    if not mm.is_dir():
        pytest.skip("Sibling mm-workflows repository is not checked out")
    source = mm / "examples" / entry
    if not (mm / "wic/tools").is_dir() and legacy.peek_wic_dialect(source.read_text(encoding="utf-8")) == "0.0.1":
        pytest.skip("This mm-workflows revision predates the native corpus")
    with patch.object(legacy, "load_legacy_wic", side_effect=AssertionError(f"{entry} used the legacy door")):
        result = driver.compile_workflow(source, out_dir=tmp_path)
    assert result.ok and result.artifact is not None and result.root_path is not None, result.diagnostics
    assert_no_proprietary_keys(result.artifact.files)
    validate_cwl(result.root_path)
