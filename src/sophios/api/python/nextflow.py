"""What compiling to Nextflow raises: `NotLowered`, a `ValueError` holding, as error diagnostics, every construct of
the workflow the Nextflow target cannot run, each with its code and a fix.

`Workflow.compile(target="nextflow")` returns a `CompiledNextflowWorkflow`, whose `pipeline` holds the files it
writes.
"""

from sophios.ir.refusals import NotLowered

__all__ = ["NotLowered"]
