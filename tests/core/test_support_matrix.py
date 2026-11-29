"""The support matrix and the table of CWL fields are complete against the CWL schema."""
from importlib.resources import files

import pytest
import yaml
from cwl_utils.parser import cwl_v1_2

from sophios.lang import SUPPORT_MATRIX, Support
from sophios.lang.cwl_fields import FIELDS, REQUIREMENT_CLASSES, State


@pytest.mark.fast
def test_every_schema_field_is_classified() -> None:
    """A field the CWL schema has and the matrix lacks, or one the schema dropped, fails here; every row carries one of
    the three classifications."""
    for class_name, table in SUPPORT_MATRIX.items():
        schema_fields = set(getattr(cwl_v1_2, class_name).attrs)
        assert set(table) == schema_fields, (
            f'{class_name}: unclassified {schema_fields - set(table)}, stale {set(table) - schema_fields}')
        assert all(support in Support for support in table.values())


def _declared_fields(cwl_class: str) -> set[str]:
    """The fields cwl_utils declares for a CWL class, or cwltool's extension schema for a `cwltool:` one."""
    if cwl_class.startswith('cwltool:'):
        schema = yaml.safe_load(files('cwltool').joinpath('extensions-v1.2.yml').read_text('utf-8'))
        [record] = [item for item in schema['$graph'] if item.get('name') == cwl_class.removeprefix('cwltool:')]
        return set(record['fields'])
    return set(getattr(cwl_v1_2, cwl_class).attrs)


@pytest.mark.fast
def test_the_table_of_cwl_fields_classifies_every_field_cwl_declares() -> None:
    """Each class's rows are the fields cwl_utils or cwltool declares, Sophios's own classes' as the support matrix
    has them; and each requirement class is a CWL class, with its fields unless it is refused."""
    assert {cwl_class: set(FIELDS[cwl_class]) for cwl_class in SUPPORT_MATRIX} == {
        cwl_class: set(fields) for cwl_class, fields in SUPPORT_MATRIX.items()}
    assert {cwl_class: set(rows) for cwl_class, rows in FIELDS.items()} == {
        cwl_class: _declared_fields(cwl_class) for cwl_class in FIELDS}
    for classes in REQUIREMENT_CLASSES.values():
        for name, row in classes.items():
            assert _declared_fields(name) and (row.state is State.REJECTED or name in FIELDS), name
