"""The direct typed front end: a parse, then Resolve, then Lower."""
from ..lang import Diagnostics, ParseResult
from .foreign import ForeignReader
from .lower import lower
from .resolve import RegistrySnapshot, ToolCheck, resolve
from .types import PhaseResult


def front_end(parsed: ParseResult, registry: RegistrySnapshot, *, reader: ForeignReader, name: str = 'workflow',
              check: ToolCheck | None = None, lang_version: str | None = None) -> PhaseResult:
    """Run the direct typed chain from a root already parsed; no mapping or
    text adapter sits within it. The graph, when every phase succeeded, and
    the diagnostics of the furthest phase reached. `reader` reads what the
    language holds no node of; `lang_version` is the version of an untagged root."""
    if parsed.document is None or parsed.diagnostics.has_errors:
        return PhaseResult(None, parsed.diagnostics)
    resolved = resolve(parsed.document, registry, reader=reader, name=name, check=check, lang_version=lang_version)
    if resolved.document is None:
        return PhaseResult(None, resolved.diagnostics)
    lowered = lower(resolved.document, reader=reader)
    return PhaseResult(lowered.graph, Diagnostics([*resolved.diagnostics, *lowered.diagnostics]))
