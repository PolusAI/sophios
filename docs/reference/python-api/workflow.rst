Authoring SDK (``sophios.api.python``)
======================================

Authoring classes (``Workflow``, ``Step``, ``Tool``), port tables (``Inputs``,
``Outputs``), tool output captures (``stdout``, ``stderr``, ``path``, ``glob``,
``text``), and execution specs (``Needs``, ``Stage``, ``StageText``, ``Runtime``).

.. code-block:: python

   from sophios.api.python import (
       Inputs,
       Needs,
       Outputs,
       Runtime,
       Stage,
       StageText,
       Step,
       Tool,
       Workflow,
       glob,
       path,
       stderr,
       stdout,
       text,
   )

.. automodule:: sophios.api.python
   :members: Workflow, Step, Tool, Inputs, Outputs, glob, path, text, Needs, Stage, StageText, Runtime
   :show-inheritance:

.. py:data:: sophios.api.python.stdout

   Callable stream capture for standard output. Use bare (`stdout`) or with an explicit
   filename and optional `File(...)` type (`stdout('counts.txt')`).

.. py:data:: sophios.api.python.stderr

   Callable stream capture for standard error. Use bare (`stderr`) or with an explicit
   filename and optional `File(...)` type (`stderr('err.log')`).
