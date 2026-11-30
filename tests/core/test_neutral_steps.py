"""A step's scatter, merge, pick and `when` are Sophios's own meanings; what no node holds rides unread."""
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sophios.cwl.importer import READER
from sophios.ir.types import StepNode
from sophios.lang.sealed import ForeignKind
from sophios.lang.nodes import InputRecord, Value
from sophios.lang.subset import Boolean, Expr, Number, Op, Ref, Text, parse, written_text
from sophios.lang.types import UnnamedWay

from .hermetic import compile_hermetic, cwl_tree


def _steps(**fields: object) -> dict[str, Any]:
    """Two calls of `mk_file`, the second written with `fields`."""
    return {'steps': [{'id': 'mk_file', 'in': {'name': {'wic_inline_input': 'a.txt'}}},
                      {'id': 'mk_file', 'in': {'name': {'wic_inline_input': 'b.txt'}}, **fields}]}


def _source(step: StepNode) -> tuple[tuple[str, Value], ...]:
    """What `step` carries sealed, verbatim."""
    assert step.sealed is not None
    return step.sealed.source


def _second(document: dict[str, Any]) -> dict[str, Any]:
    """The second step of the CWL `document` compiles to."""
    step: dict[str, Any] = cwl_tree(compile_hermetic(document)).cwl['steps'][1]
    return step


@pytest.mark.fast
def test_a_when_the_subset_reads_is_written_from_its_tree_and_one_it_does_not_as_it_was() -> None:
    """A `when` in the safe subset is a tree and the inputs it reads, and the CWL target writes the tree; any other
    text is unread, kept as it was and written back as it was, and it still guards its step."""
    result = compile_hermetic(_steps(when='$(inputs.name  ==  "a")'))
    guard = result.graph.steps[1].guard
    assert guard is not None and guard.expr == Op('==', (Ref('name'), Text('a'))) and guard.reads == ('name',)
    assert not _source(result.graph.steps[1])
    assert cwl_tree(result).cwl['steps'][1]['when'] == '$(inputs.name == "a")'
    for text in ('true', "${ return inputs.name == 'a'; }", '$(inputs.name ** 2)'):
        result = compile_hermetic(_steps(when=text))
        guard = result.graph.steps[1].guard
        assert guard is not None and guard.expr is None and guard.reads in ((), ('name',))
        assert dict(_source(result.graph.steps[1]))['when'] == text
        assert cwl_tree(result).cwl['steps'][1]['when'] == text


@pytest.mark.fast
def test_a_scatter_method_the_standard_lacks_is_unread_and_written_back() -> None:
    """No node holds an unknown method: the scatter has none and the step carries it unread, which CWL gets back where
    it was."""
    result = compile_hermetic(_steps(scatterMethod='bogus'))
    assert result.graph.steps[1].scatter is None
    sealed = result.graph.steps[1].sealed
    assert sealed is not None and dict(sealed.source) == {'scatterMethod': 'bogus'}
    assert [(item.name, item.kind) for item in sealed.items] == [('scatterMethod', ForeignKind.TOOL_FEATURE)]
    assert _second(_steps(scatterMethod='bogus'))['scatterMethod'] == 'bogus'


@pytest.mark.fast
def test_a_scatter_method_the_standard_lacks_is_an_unknown_the_scatter_holds() -> None:
    """With a scatter to hold it, the unknown method is the scatter's, not unread on the step, and CWL gets it back
    where the method goes."""
    document = {'steps': [{'id': 'mk_file', 'in': {'name': {'wic_inline_input': ['a.txt', 'b.txt']}},
                           'scatter': 'name', 'scatterMethod': 'bogus'}]}
    result = compile_hermetic(document)
    step = result.graph.steps[0]
    assert step.scatter is not None and step.scatter.method == UnnamedWay('bogus')
    assert step.sealed is not None and 'scatterMethod' not in dict(step.sealed.source) and not step.sealed.items
    assert cwl_tree(result).cwl['steps'][0]['scatterMethod'] == 'bogus'


@pytest.mark.fast
@pytest.mark.parametrize('field, known', [('linkMerge', 'merge_flattened'), ('pickValue', 'first_non_null')])
def test_a_merge_or_pick_the_standard_lacks_is_unknown_and_one_it_has_is_a_meaning(field: str, known: str) -> None:
    """A step input that merges or picks as no way of the standard does holds an `UnnamedWay` of it, for the target that
    refuses it by name, and no field; a way of the standard is a meaning and no field."""
    unread = InputRecord(fields=(('default', 1), (field, 'bogus'), ('label', 'x'), ('loadContents', True)))
    assert (unread.merge, unread.pick) in ((UnnamedWay('bogus'), None), (None, UnnamedWay('bogus')))
    assert unread.passthrough == (('label', 'x'), ('loadContents', True))
    assert [(item.name, item.kind) for item in READER.record(unread).items] == [
        ('loadContents', ForeignKind.TOOL_FEATURE)]
    meant = InputRecord(fields=((field, known), ('label', 'x')))
    assert (meant.merge or meant.pick) is not None and meant.passthrough == (('label', 'x'),)


_NODES = st.recursive(
    st.one_of(st.builds(Ref, st.sampled_from(['a', 'b'])), st.builds(Number, st.sampled_from(['1', '2.5', '0'])),
              st.builds(Text, st.sampled_from(['x', "it's", 'say "hi"'])), st.builds(Boolean, st.booleans())),
    lambda inner: st.one_of(
        st.builds(lambda op, left, right: Op(op, (left, right)),
                  st.sampled_from(['||', '&&', '==', '!=', '<', '>=', '+', '-', '*', '/', '%']), inner, inner),
        st.builds(lambda op, operand: Op(op, (operand,)), st.sampled_from(['u!', 'u-']), inner),
        st.builds(lambda args: Op('Math.max', args), st.tuples(inner, inner))),
    max_leaves=8)


@pytest.mark.fast
@given(_NODES)
def test_a_tree_is_written_as_a_field_that_parses_back_to_it(node: Expr) -> None:
    """The text a tree is written as reads as the same tree: a parenthesis only where precedence needs one."""
    assert parse(written_text(node)) == node
