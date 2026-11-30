"""The CWL back door: the table `CWL` that `ir.backdoor.apply` asks, and `assemble`, which writes what it lowered as
CWL v1.2 documents, a `CompilationArtifact` tree.

Its table and assembly import only `sophios.ir`, `sophios.lang` and the CWL standard's own classes.
"""
from .assemble import artifact_tree, assemble, notes
from .table import CWL

__all__ = ['CWL', 'artifact_tree', 'assemble', 'notes']
