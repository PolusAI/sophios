"""Packaged pure-0.2.0 `.wic` standard tools loaded via `importlib.resources` (zero `.cwl`)."""
from importlib import resources

__all__ = ["STD_TOOLS", "read_std_tool"]

STD_TOOLS: frozenset[str] = frozenset(("append", "cat", "echo", "list_files", "locate", "subdirectory", "touch"))


def read_std_tool(name: str) -> str | None:
    """Return the 0.2.0 `.wic` source for a packaged std tool, or None if unknown."""
    if name not in STD_TOOLS:
        return None
    return resources.files(__package__).joinpath(f"{name}.wic").read_text(encoding="utf-8")
