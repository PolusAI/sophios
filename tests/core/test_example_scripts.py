"""Verify the CWL workflows, compute requests, and tool documents produced by shipped `examples/` scripts."""
import json
from pathlib import Path
import shutil
from typing import Any

import pytest
from ruamel.yaml import YAML

from sophios.runtime._bundle import inline_cwl_artifact

from .cases import DATA, match
from .helpers import REPO_ROOT, import_python_file


@pytest.mark.fast
def test_each_shipped_script_makes_what_it_states(capsys: pytest.CaptureFixture[str]) -> None:
    """Each shipped Python script builds the compiled CWL, compute request, and Tool documents in `shipped_scripts.yaml`."""
    yaml = YAML(typ="safe")
    for script, stated in yaml.load((DATA / 'shipped_scripts.yaml').read_text(encoding='utf-8')).items():
        path = REPO_ROOT / script
        module = import_python_file(path.stem, path.resolve())
        capsys.readouterr()
        made: Any = getattr(module, stated['call'])(*stated.get('args', [])) if 'call' in stated else None
        if 'compiled' in stated:
            res = made.compile()
            assert res.artifact is not None
            compiled, _ = inline_cwl_artifact(res.artifact)
            assert match(stated['compiled'], compiled), (script, compiled)
        if 'printed' in stated:
            printed = capsys.readouterr().out
            request, _ = json.JSONDecoder().raw_decode(printed, printed.index('{'))
            assert match(stated['printed'], request), (script, request)
        for build, tool in stated.get('tools', {}).items():
            art = getattr(module, build)().emit("cwl")
            document = yaml.load(art.files[art.root_file])
            assert match(tool, document), (script, build, document)


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_the_integrated_ichnaea_script_compiles_its_hinted_tool(tmp_path: Path) -> None:
    """`ichnaea_integrated.py` writes its `.wic` tool and preserves Docker and CUDA hints in compiled CWL."""
    source = tmp_path / 'ichnaea_integrated.py'
    shutil.copyfile(REPO_ROOT / 'examples' / 'scripts' / source.name, source)
    module = import_python_file(source.stem, source)
    res = module.workflow('autoseg_workflow').compile()
    assert res.artifact is not None
    assert (tmp_path / 'built-ichnaea-autosegmentation.wic').is_file()
    inlined, _ = inline_cwl_artifact(res.artifact)
    run = inlined['steps']['autoseg']['run']
    assert 'DockerRequirement' in run.get('requirements', {}) or any(
        isinstance(e, dict) and e.get('class') == 'DockerRequirement' for e in run.get('requirements', [])
    )
    hints = run.get('hints', [])
    assert 'cwltool:CUDARequirement' in hints or any(
        isinstance(e, dict) and e.get('class') == 'cwltool:CUDARequirement' for e in hints
    )
