"""Verify that every `docs/cookbook/` `(stem.py, stem.wic)` pair elaborates identically and matches `README.md`."""
from pathlib import Path
import re

import pytest

from sophios import diagnostics, driver
from sophios.api.python import Tool, Workflow
from sophios.doors import legacy
from sophios.kernel import abt

from .helpers import ADAPTERS, REPO_ROOT, import_python_file

COOKBOOK = REPO_ROOT / "docs" / "cookbook"
PAIR_STEMS = sorted(path.stem for path in COOKBOOK.glob("*.py"))


def _legacy_policy_for(stem: str) -> legacy.InferencePolicy:
    renamings = legacy.InferencePolicy().renaming_conventions
    if stem == "naming_renamed":
        renamings = (*renamings, ("abstract", "summary"))
    return legacy.InferencePolicy(renaming_conventions=renamings)


@pytest.mark.fast
@pytest.mark.parametrize("stem", PAIR_STEMS)
def test_cookbook_pair_compiles_consistently(stem: str, tmp_path: Path) -> None:
    """Each `(stem.py, stem.wic)` pair compiles to alpha-equivalent Kernel ABT (or matching `E208` refusal)."""
    py_path = COOKBOOK / f"{stem}.py"
    wic_path = COOKBOOK / f"{stem}.wic"
    assert wic_path.is_file(), f"Missing paired .wic file for {py_path.name}"
    module = import_python_file(f"cookbook_{stem}", py_path)

    if hasattr(module, "tool"):
        built_tool = module.tool()
        assert isinstance(built_tool, Tool)
        loaded_tool = Tool.load(wic_path, search_dirs=(COOKBOOK, ADAPTERS))
        assert built_tool.to_kernel() == loaded_tool.to_kernel()
        roundtrip_path = tmp_path / f"{stem}.wic"
        roundtrip_path.write_text(built_tool.write_wic(), encoding="utf-8")
        assert Tool.load(roundtrip_path, search_dirs=(COOKBOOK, ADAPTERS)).to_kernel() == built_tool.to_kernel()
        return

    if stem == "greeting_graph_inferred":
        res = driver.compile_workflow(
            wic_path,
            target="cwl",
            search_dirs=(COOKBOOK, ADAPTERS),
            legacy_policy=_legacy_policy_for(stem),
        )
        assert not res.ok
        assert any(d.code is diagnostics.Code.E208 for d in res.diagnostics)
        with pytest.raises(diagnostics.SophiosError) as caught:
            module.workflow()
        assert any(d.code is diagnostics.Code.E208 for d in caught.value.diagnostics)
        return

    py_wf = module.workflow()
    assert isinstance(py_wf, Workflow)
    py_compiled = py_wf.compile(target="cwl")
    assert py_compiled.ok

    wic_text = wic_path.read_text(encoding="utf-8")
    wic_res = driver.compile_workflow(
        wic_path,
        target="cwl",
        search_dirs=(COOKBOOK, ADAPTERS),
        legacy_policy=_legacy_policy_for(stem),
    )
    assert wic_res.ok and wic_res.workflow is not None

    if legacy.peek_wic_dialect(wic_text, path=str(wic_path)) != "0.0.1":
        assert abt.alpha_equiv(py_wf.to_kernel(), wic_res.workflow), stem
        written_root = tmp_path / f"{stem}.wic"
        written_root.write_text(py_wf.write_wic(), encoding="utf-8")
        roundtrip_wf = Workflow.from_wic(written_root, search_dirs=(COOKBOOK, ADAPTERS))
        assert abt.alpha_equiv(py_wf.to_kernel(), roundtrip_wf.to_kernel()), stem
    elif stem == "watched":
        assert abt.alpha_equiv(py_wf.to_kernel(), wic_res.workflow), stem


@pytest.mark.fast
def test_readme_blocks_match_cookbook_and_example_files() -> None:
    """Every `README.md` fenced block headed `# <filename>` matches its disk file byte-for-byte."""
    sources = {
        "greeting.wic": COOKBOOK / "greeting.wic",
        "greeting.py": COOKBOOK / "greeting.py",
        "count_words.py": REPO_ROOT / "examples" / "scripts" / "count_words.py",
    }
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    shown = {
        block.split("\n", 1)[0][2:]: block.split("\n", 1)[1]
        for block in re.findall(r"```(?:yaml|python)\n(# \S+\n.*?)```", readme, re.DOTALL)
    }
    assert shown == {name: path.read_text(encoding="utf-8") for name, path in sources.items()}
