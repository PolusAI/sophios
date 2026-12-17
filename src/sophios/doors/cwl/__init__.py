"""CWL v1.2 front-door importer (`cwl-utils`) and back-door lowering."""
from ._bundle import flatten_cwl_artifact, inline_cwl_artifact
from .backdoor import CWL_MAX_SAFE_INT, CwlBackdoor, CwlIntOverflowError, decode_cwl, encode_cwl
from .codec import EdamCodec
from .importer import CwlImporter

__all__ = [
    "CWL_MAX_SAFE_INT",
    "CwlBackdoor",
    "CwlImporter",
    "CwlIntOverflowError",
    "EdamCodec",
    "decode_cwl",
    "encode_cwl",
    "flatten_cwl_artifact",
    "inline_cwl_artifact",
]
