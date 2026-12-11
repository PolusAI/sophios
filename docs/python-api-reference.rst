Python API reference
====================

What are the exact signatures of the Python API? Three modules make it up:

- ``sophios.api.python`` exports ``Workflow``, ``Step``, and ``Tool``;
- ``sophios.api.python.types`` exports 0.2.0 port types, ``Inputs``/``Outputs``, ``Output`` and its sources (``stdout``, ``stderr``, ``glob``, ``path``, ``text``), ``Needs``, ``Stage``/``StageText``, ``Runtime``, ``Label``/``Labels``, ``Enum``/``symbol``, ``Null``, ``box``/``unbox``, and relational combinators (``flatten``, ``zip``, ``product``, ``group_by``, ``join``);
- ``sophios.api.python.legacy`` holds the quarantined CWL v1.2 ``CommandLineTool`` builder, bridged into 0.2.0 workflows via ``Tool.from_clt(clt)``.

.. code-block:: python

   from sophios.api.python import Step, Tool, Workflow, types
   from sophios.api.python.legacy import CommandLineTool, Input, Inputs, Output, Outputs, cwl

Execution settings and runner configurations (``RunConfig``, ``SlurmSettings``,
``Cwltool``, ``Toil``, ``Nextflow``) live in ``sophios.runners``, and
stage-indexed diagnostics (``SophiosError``, ``Diagnostic``, ``Code``) live in
``sophios.diagnostics``.

sophios.api.python
------------------

.. automodule:: sophios.api.python
   :members: Workflow, Step, Tool

sophios.api.python.types
------------------------

.. automodule:: sophios.api.python.types
   :members:

sophios.api.python.legacy
-------------------------

.. automodule:: sophios.api.python.legacy
   :members:
