Python API reference
====================

This page lists every class and function of the Python API, with its exact
signature. Three modules make it up:

- ``sophios.api.python`` exports ``Tool``, ``Step`` and ``Workflow``;
- ``sophios.api.python.types`` exports the types (``File``, ``Dir``,
  ``String``, ``Int``, ``List``, ``Opt``, ``Record``, ``Sum``, ``Enum`` and
  ``symbol``, ``Some`` and ``Null``), ``Inputs`` and ``Outputs``, ``Output``
  and its sources (``stdout``, ``stderr``, ``glob``, ``path``, ``text``),
  ``Needs``, ``Stage`` and ``StageText``, ``Runtime``, ``Label`` and
  ``Labels``, and the steps that reshape values (``flatten``, ``zip``,
  ``product``, ``group_by``, ``join``, ``box``, ``unbox``);
- ``sophios.api.python.legacy`` holds the CWL v1.2 ``CommandLineTool``
  builder, for a tool that needs CWL the ``.wic`` language cannot say;
  ``Tool.from_clt(clt)`` makes one a ``Tool``.

.. code-block:: python

   from sophios.api.python import Step, Tool, Workflow, types
   from sophios.api.python.legacy import CommandLineTool

Run settings and runners (``RunConfig``, ``SlurmSettings``, ``Cwltool``,
``Toil``, ``Nextflow``) are in ``sophios.runners``, and errors
(``SophiosError``, ``Diagnostic``, ``Code``) in ``sophios.diagnostics``.
:doc:`Words used in these pages <words>` defines the words this page uses.

Four rules hold across the API:

- Any value a step takes can be a function of the item: a Python function
  that Sophios calls once, when it builds the step, with a placeholder for
  the item. What it returns becomes part of the ``.wic``. It works in
  ``.bind``, ``.each`` and ``.when``, in ``group_by(key=...)`` and
  ``join(on=...)``, and in ``.opt`` and ``.repeat`` of a command. The items
  come by position, in the order they were named; a wrong number of
  parameters is ``E102``, and parameter names are never read.
- A match is keyed by the cases of the type it matches: an Enum's own
  members, ``Some`` and ``Null`` for an optional value, ``File`` and ``Dir``
  for a value that is one or the other, and the cases of a declared ``Sum``.
  A string is never a key. Any other key is ``E205``.
- Whatever workflow Sophios reads (a ``.wic`` file in either format, a CWL
  file, a Nextflow process), it writes as a current ``.wic`` file that reads
  back to the same workflow, or refuses with ``E301`` and names the part the
  current format cannot say. In Python,
  ``write_wic()`` writes it.
- A value lives in one place. A folder written in place on an input a tool
  writes into, such as ``outDir: results``, stays a folder in the workflow;
  only a run on cwltool or Toil also puts it in the job, because those
  runners make an output folder only when the job names it.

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
