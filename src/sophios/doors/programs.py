"""Where the programs that run a workflow are: one rule for a run and for an import."""
import os
import shutil
import sysconfig

__all__ = ["runner_program"]


def runner_program(name: str) -> str | None:
    """Where the program `name` that runs a workflow is: this Python environment's own, else the
    first on PATH; None when there is neither.

    This environment's first, so a run started from an interpreter whose environment is not
    activated (a notebook kernel, `/path/to/env/bin/python -m sophios`) runs the runner installed
    beside it.
    """
    return shutil.which(name, path=os.pathsep.join([sysconfig.get_path('scripts'),
                                                    os.environ.get('PATH', os.defpath)]))
