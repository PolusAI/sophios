Pure Data Types (``sophios.api.python.types``)
==============================================

Pure value types (``Bool``, ``Int``, ``Float``, ``String``, ``File``, ``Dir``,
``Unit``, ``Any``), compound constructors (``List``, ``Map``, ``Opt``, ``Record``,
``Sum``, ``Enum``, ``symbol``), and ``Opt`` sentinels (``Some``, ``Null``).

Port tables (``Inputs``, ``Outputs``), tool output captures (``stdout``,
``stderr``, ``path``, ``glob``, ``text``), and execution specs (``Needs``,
``Stage``, ``StageText``, ``Runtime``) live in :doc:`workflow`
(``sophios.api.python``). Relational and dynamic step constructors
(``flatten``, ``product``, ``group_by``, ``join``, ``box``, ``unbox``) live on
:class:`sophios.api.python.Step`.

.. code-block:: python

   from sophios.api.python.types import (
       Any,
       Bool,
       Dir,
       Enum,
       File,
       Float,
       Int,
       List,
       Map,
       Null,
       Opt,
       Record,
       Some,
       String,
       Sum,
       Unit,
       symbol,
   )

.. automodule:: sophios.api.python.types
   :members:
   :show-inheritance:
