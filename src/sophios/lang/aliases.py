"""The names Sophios gives a plain mapping by what it holds: a JSON value or a YAML document."""
from typing import Any, TypeAlias

# See https://mypy.readthedocs.io/en/stable/kinds_of_types.html#type-aliases

Json: TypeAlias = dict[str, Any]
Yaml: TypeAlias = dict[str, Any]
