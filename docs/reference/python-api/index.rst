Python & Developer API Reference
================================

Every page in this section is generated directly from the live Python signatures
and Google-style ``Args`` / ``Returns`` / ``Raises`` docstrings in ``src/sophios/``.

.. code-block:: python

   from sophios.api.python import Inputs, Needs, Outputs, Step, Tool, Workflow, stdout
   from sophios.api.python.types import Dir, File, List, Opt, String
   from sophios.runners import Cwltool, Nextflow, RunConfig, SlurmSettings, Toil
   from sophios.diagnostics import Code, Diagnostic, SophiosError

.. list-table:: Module Map
   :header-rows: 1
   :widths: 28 22 50

   * - Module
     - Stability
     - Purpose
   * - :doc:`workflow`
     - Public SDK
     - ``Workflow``, ``Step``, ``Tool``, ``Inputs``, ``Outputs``, captures (``stdout``, ``stderr``, ``path``, ``glob``, ``text``), specs (``Needs``, ``Stage``, ``StageText``, ``Runtime``)
   * - :doc:`types`
     - Public SDK
     - Pure data types (``Bool``, ``Int``, ``Float``, ``String``, ``File``, ``Dir``, ``List``, ``Map``, ``Opt``, ``Record``, ``Sum``, ``Enum``, ``Unit``, ``Any``, ``symbol``, ``Some``, ``Null``)
   * - :doc:`runners`
     - Public SDK
     - ``Cwltool``, ``Toil``, ``Nextflow``, ``RunConfig``, ``SlurmSettings``, ``RunSettings``
   * - :doc:`diagnostics`
     - Public SDK
     - ``SophiosError``, ``Diagnostic``, ``Code``, ``SourceSpan``, ``Locator``
   * - :doc:`sites-and-compute`
     - Experimental
     - ``sophios.sites`` (``Machine``, ``Slurm``, ``Run``) and ``sophios.compute`` (``Service``, ``Run``)
   * - :doc:`legacy-cwl`
     - Escape hatch
     - ``sophios.api.python.legacy`` CWL v1.2 ``CommandLineTool`` builder
   * - :doc:`driver-and-doors`
     - Developer API
     - ``sophios.driver`` (``compile_workflow``, ``load``, ``draw_workflow``) and ``sophios.doors.protocols`` (``Importer``, ``Backdoor``, ``Artifact``)

.. toctree::
   :maxdepth: 1

   workflow
   types
   runners
   diagnostics
   sites-and-compute
   legacy-cwl
   driver-and-doors
