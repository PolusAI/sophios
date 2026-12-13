Compiler Driver & Door Protocols (Developer API)
================================================

Programmatic entry points for embedding the Sophios compiler pipeline
(``sophios.driver``) or implementing new language front doors and target back
doors (``sophios.doors.protocols``).

``sophios.driver``
------------------

.. automodule:: sophios.driver.compile
   :members: CompileResult, compile_task, compile_workflow

.. automodule:: sophios.driver.frontdoor
   :members: CompositeResolver, load

.. automodule:: sophios.driver.draw
   :members: GraphOptions, GraphSettings, draw_workflow, options_from_settings

.. automodule:: sophios.driver.targets
   :members: get_backdoor, write_artifact

``sophios.doors.protocols``
---------------------------

.. automodule:: sophios.doors.protocols
   :members: Importer, Backdoor, LoadedTarget, Artifact, Lowered, Refused, IntDomain, target_diag, file_uri_to_path, sanitize_ident
   :show-inheritance:
