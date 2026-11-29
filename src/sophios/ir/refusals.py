"""What a target refuses: the error that carries every refusal at once. Refusing is a target's job; the view
(`sophios.ir.resolved`) refuses nothing."""
from collections.abc import Iterable

from ..lang.diagnostics import Diagnostic, Diagnostics, lines


class NotLowered(ValueError):
    """What a target refuses to lower: every refusal, all at once, as error `diagnostics`, each with its fix.

    Its text is its `diagnostics`, as Sophios prints any error.
    """

    def __init__(self, diagnostics: Iterable[Diagnostic]) -> None:
        self.diagnostics = Diagnostics(diagnostics)
        super().__init__('\n'.join(lines(self.diagnostics)))
