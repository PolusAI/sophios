"""The table of CWL fields is complete against the CWL schema."""
from importlib.resources import files

import pytest
import yaml
from cwl_utils.parser import cwl_v1_2

from sophios.cwl.importer.fields import FIELDS, REQUIREMENT_CLASSES, State


def _declared_fields(cwl_class: str) -> set[str]:
    """The fields cwl_utils declares for a CWL class, or cwltool's extension schema for a `cwltool:` one."""
    if cwl_class.startswith('cwltool:'):
        schema = yaml.safe_load(files('cwltool').joinpath('extensions-v1.2.yml').read_text('utf-8'))
        [record] = [item for item in schema['$graph'] if item.get('name') == cwl_class.removeprefix('cwltool:')]
        return set(record['fields'])
    return set(getattr(cwl_v1_2, cwl_class).attrs)


@pytest.mark.fast
def test_the_table_of_cwl_fields_classifies_every_field_cwl_declares() -> None:
    """Each class's rows are the fields cwl_utils or cwltool declares; and each requirement class is a CWL class, with
    its fields unless it is refused."""
    assert {cwl_class: set(rows) for cwl_class, rows in FIELDS.items()} == {
        cwl_class: _declared_fields(cwl_class) for cwl_class in FIELDS}
    for classes in REQUIREMENT_CLASSES.values():
        for name, row in classes.items():
            assert _declared_fields(name) and (row.state is State.REJECTED or name in FIELDS), name
