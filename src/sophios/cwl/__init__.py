"""CWL v1.2: the importer that reads it, the back door that writes it, and cwltool's tool helpers."""
from typing import Final

#: The CWL version Sophios writes, and reads every tool as: every generated document declares this one.
CWL_VERSION: Final = 'v1.2'
