"""Language versions: no document needs a tag, and one tagged with an older version says and runs nothing newer, nor
do the untagged documents it runs; the compiled CWL carries none of it."""
import shutil
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from hypothesis import example, given
from hypothesis import strategies as st

from sophios.compiler import CompileSettings
from sophios.frontdoor import bundle_from_disk
from sophios.lang import KNOWN_VERSIONS
from sophios.lang.diagnostics import SophiosError
from sophios.lang.error_codes import SophiosErrorCode
from sophios.targets import compile_source
import sophios.cli
import sophios.main

from .budgets import budget
from .cases import DATA
from .test_setup import load_test_registry

#: The key earlier Sophios versions annotated compiled CWL with.
ANNOTATION_KEY = 'sophios:lang_version'

_TAGS = st.none() | st.sampled_from(KNOWN_VERSIONS)


class Tree(NamedTuple):
    """A root, maybe as the implementation body it selects, maybe through a child workflow, running a tool: `.cwl`,
    a `.wic` file, or an inline `.wic` body."""

    root: str | None
    requested: str | None
    body: bool
    body_tag: str | None
    child: str | None
    through_child: bool
    tool: str
    tool_tag: str | None


def _expected(tree: Tree) -> str | SophiosErrorCode:
    """The oracle: the version the root is read under, or the code the first broken rule is refused with."""
    if '9.9.9' in (tree.requested, tree.root) or (tree.body and tree.body_tag == '9.9.9'):
        return SophiosErrorCode.UNKNOWN_LANG_VERSION
    order = KNOWN_VERSIONS.index
    root = tree.root or tree.requested or KNOWN_VERSIONS[-1]
    if tree.body and tree.body_tag is not None:
        if order(tree.body_tag) > order(root):
            return SophiosErrorCode.LANG_VERSION_TOO_OLD
        root = tree.body_tag
    runner = root
    if tree.through_child:
        runner = tree.child or root
        if order(runner) > order(root):
            return SophiosErrorCode.LANG_VERSION_TOO_OLD
    tool = runner if tree.tool == 'inline' else tree.tool_tag or runner
    if tree.tool != 'cwl' and (order(tool) < order('0.2.0') or order(tool) > order(runner)):
        return SophiosErrorCode.LANG_VERSION_TOO_OLD
    return root


def _tag(tag: str | None) -> str:
    """The `wic:` line that tags a document with `tag`; none for None."""
    if tag is None:
        return ''
    return f'wic: {{lang_version: "{tag}"}}\n'


def _write(tree: Tree, base: Path) -> Path:
    """The files of `tree` in `base`, and the root's path."""
    shutil.copy(DATA / 'lang_version' / 'echo.cwl', base)
    (base / 'echo.wic').write_text(_tag(tree.tool_tag) + 'command: echo\n', encoding='utf-8')
    runs = {'cwl': '  run: echo.cwl\n', 'file': '  run: echo.wic\n', 'inline': '  run: {command: echo}\n'}[tree.tool]
    if tree.through_child:
        (base / 'child.wic').write_text(f'{_tag(tree.child)}steps:\n- id: run\n{runs}', encoding='utf-8')
        runs = '  run: child.wic\n'
    steps = f'steps:\n- id: run\n{runs}'
    if not tree.body:
        (base / 'root.wic').write_text(_tag(tree.root) + steps, encoding='utf-8')
        return base / 'root.wic'
    body = textwrap.indent(_tag(tree.body_tag) + steps, ' ' * 6)
    sidecar = f'wic:\n  lang_version: "{tree.root}"\n' if tree.root is not None else 'wic:\n'
    (base / 'root.wic').write_text(
        f'{sidecar}  default_implementation: b\n  implementations:\n    b:\n{body}steps: []\n', encoding='utf-8')
    return base / 'root.wic'


@pytest.mark.fast
@given(st.builds(Tree, _TAGS | st.just('9.9.9'), _TAGS | st.just('9.9.9'), st.booleans(), _TAGS | st.just('9.9.9'),
                 _TAGS, st.booleans(), st.sampled_from(['cwl', 'file', 'inline']), _TAGS))
@example(Tree(None, '9.9.9', False, None, None, False, 'cwl', None))
@example(Tree('9.9.9', None, False, None, None, False, 'cwl', None))
@example(Tree('9.9.9', None, True, '0.2.0', None, False, 'cwl', None))
@example(Tree('0.2.0', None, True, None, None, False, 'file', '0.2.0'))
@example(Tree('0.0.1', None, True, '0.2.0', None, False, 'file', '0.2.0'))
@example(Tree(None, None, False, None, None, True, 'file', None))
@example(Tree(None, None, False, None, '0.0.1', True, 'cwl', None))
@example(Tree('0.0.1', None, False, None, None, True, 'file', None))
@budget(40)
def test_a_tag_holds_a_document_and_what_it_runs(tree: Tree) -> None:
    """An untagged root is the version asked for, else the newest, and any other untagged document its caller's.
    Running a newer document, or a tool under 0.2.0, is wic060; an unknown version is wic017."""
    expected = _expected(tree)
    with tempfile.TemporaryDirectory() as scratch:
        root = _write(tree, Path(scratch))
        try:
            result = compile_source(bundle_from_disk(root, {}, {}), CompileSettings(lang_version=tree.requested))
        except SophiosError as error:
            assert error.diagnostics[0].code is expected, error
            return
    assert result.lang_version == expected


@pytest.mark.skip_pypi_ci
@pytest.mark.fast
def test_a_compile_reports_the_root_version_and_writes_none(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Each document of tests/core/data/lang_version through the command line: a 9.9.9 tag on a called workflow or
    on an implementation body, selected or not, is wic017, as are `--lang_version 9.9.9` and
    `compile(lang_version='9.9.9')`.
    A compile names the root's version, on the command line and as `CompiledWorkflow.lang_version`, and the CWL it
    writes has no `sophios` key or prefix."""
    monkeypatch.chdir(tmp_path)

    def compile_file(name: str, *flags: str) -> None:
        monkeypatch.setattr(sys, 'argv', ['sophios', '--yaml', str(DATA / 'lang_version' / name),
                                          '--generate_cwl_workflow', *flags])
        sophios.main._main(*sophios.cli.parser.parse_known_args())

    for name, flags in [('calls_a_pin.wic', ()), ('implementation_pins.wic', ()), ('unselected_body_pins_none.wic', ()),
                        ('unpinned.wic', ('--lang_version', '9.9.9'))]:
        with pytest.raises(SophiosError) as caught:
            compile_file(name, *flags)
        assert caught.value.diagnostics[0].code is SophiosErrorCode.UNKNOWN_LANG_VERSION, name
    compile_file('pinned.wic', '--lang_version', '0.2.0')
    assert 'Sophios lang_version: 0.0.1' in capsys.readouterr().out
    written = yaml.safe_load((tmp_path / 'autogenerated' / 'pinned.cwl').read_text(encoding='utf-8'))
    assert ANNOTATION_KEY not in written and 'sophios' not in written.get('$namespaces', {})

    from sophios.api.python.workflow import Workflow
    tools = load_test_registry().tools
    workflow = Workflow.from_wic(DATA / 'lang_version' / 'unpinned.wic', tool_registry=tools)
    with pytest.raises(SophiosError) as caught:
        workflow.compile(tool_registry=tools, lang_version='9.9.9')
    assert caught.value.diagnostics[0].code is SophiosErrorCode.UNKNOWN_LANG_VERSION
    assert workflow.compile(tool_registry=tools, lang_version='0.0.1').lang_version == '0.0.1'
    compiled = workflow.compile(tool_registry=tools)
    assert compiled.lang_version == KNOWN_VERSIONS[-1]
    assert ANNOTATION_KEY not in compiled.cwl_workflow and 'sophios' not in compiled.cwl_workflow.get('$namespaces', {})
