"""CWL v1.2 target: lowering, post-compilation rewrites, YAML serialization, and cwltool tool helpers."""
from typing import Final

#: The CWL version Sophios writes, and reads every tool as: every generated document declares this one.
CWL_VERSION: Final = 'v1.2'
