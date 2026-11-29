"""A step's `when`, a tree of the safe subset (`lang.subset`), as the Groovy that decides it for one task.

The Groovy means what the JavaScript means: numbers are doubles, each input typed a number read as one whatever its
value's text, a `null` test also takes the pipeline's none, `[]`, and every number a condition computes passes
`sophiosFinite`, which stops the run on one that is not finite.
"""
from collections.abc import Collection, Mapping

from ...lang.subset import Boolean, Expr, Null, Number, Op, Ref, Text, source_text
from . import groovy


def decided(node: Expr, values: Mapping[str, str], numbers: Collection[str], where: str) -> str:
    """`node` as a Groovy boolean expression, each input read from the Groovy expression `values` gives it, those in
    `numbers` as doubles; `where` names the condition in the message of a number that is not finite."""
    inputs = '[' + ', '.join(f'{groovy.string(name)}: {value}' for name, value in values.items()) + ']'
    if not values:
        inputs = '[:]'
    return _Rendering(values, groovy.string(where), inputs, numbers).go(node)


class _Rendering:
    """What the rendering of one condition reads: where each input is, and which inputs are numbers."""

    def __init__(self, values: Mapping[str, str], where: str, inputs: str, numbers: Collection[str]) -> None:
        self.values = values
        self.where = where
        self.inputs = inputs
        self.numbers = numbers

    def finite(self, expression: str, node: Op) -> str:
        return f'sophiosFinite({expression}, {self.where}, {groovy.string(source_text(node))}, {self.inputs})'

    def go(self, node: Expr) -> str:
        match node:
            case Number(text=text):
                return f'Double.valueOf({groovy.string(text)})'
            case Text(value=value):
                return groovy.string(value)
            case Boolean(value=value):
                return 'true' if value else 'false'
            case Null():
                return 'null'
            case Ref(name=name):
                value = self.values[name]
                return f'(({value}) as double)' if name in self.numbers else value
            case Op():
                return self.operation(node, [self.go(arg) for arg in node.args])

    def operation(self, node: Op, args: list[str]) -> str:
        """An operator or call over its rendered operands."""
        match node.op:
            case 'u!':
                return f'(!{args[0]})'
            case 'u-':
                return self.finite(f'(-{args[0]})', node)
            case 'u+':
                return args[0]
            case '&&' | '||' | '<' | '<=' | '>' | '>=':
                return f'({args[0]} {node.op} {args[1]})'
            case '==' | '===' | '!=' | '!==' if any(isinstance(arg, Null) for arg in node.args):
                other = args[1] if isinstance(node.args[0], Null) else args[0]
                absent = f'({other} == null || {other} == [])'
                return absent if node.op in ('==', '===') else f'(!{absent})'
            case '==' | '===':
                return f'({args[0]} == {args[1]})'
            case '!=' | '!==':
                return f'({args[0]} != {args[1]})'
            case '+' | '-' | '*' | '/' | '%':
                return self.finite(f'({args[0]} {node.op} {args[1]})', node)
            case 'Math.round':
                return self.finite(f'sophiosRound({args[0]})', node)
            case 'Math.pow':
                return self.finite(f'StrictMath.pow({", ".join(args)})', node)
            case 'Math.min' | 'Math.max':
                folded = args[0]
                for arg in args[1:]:
                    folded = f'{node.op}({folded}, {arg})'
                return self.finite(folded, node)
        return self.finite(f'{node.op}({", ".join(args)})', node)
