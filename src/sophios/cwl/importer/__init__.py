"""The CWL importer: a CWL tool, or the CWL a `.wic` tool carries beside its lines, read into the language's nodes.

It imports only `sophios.lang` and the CWL standard's own loader.
"""
from .loader import Process, Written, load_process, read_tool, tool_process, tool_text
from .reader import READER
from .tool import node
from .wic import wic_node

__all__ = ['READER', 'Process', 'Written', 'load_process', 'node', 'read_tool', 'tool_process', 'tool_text',
           'wic_node']
