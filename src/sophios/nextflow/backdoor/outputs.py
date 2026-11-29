"""The workflow outputs: each copied into the run's `-output-dir`, under a folder of its own name, and recorded on
standard output as `sophios-output` and the JSON of its name and value, which is what a run reads back."""
from collections.abc import Callable, Mapping
from typing import Final

from ...ir.backdoor import AppliedView, Key
from ...ir.resolved import Ref, Through, output_sources
from . import groovy
from .pieces import Piece, Publish
from .workflow import row

#: What starts the line that records a workflow output.
OUTPUT_MARKER: Final = 'sophios-output'


def published(applied: AppliedView[Piece], names: Mapping[str, str], source: Callable[[Ref], str]) -> list[str]:
    """The entry workflow's lines that copy and record every workflow output once all are made, each output by its
    identifier in `names`, its value the channel `source` gives of where it comes from through every call."""
    view = applied.view
    if not view.outputs:
        return []
    channels: list[str] = []
    depths: list[str] = []
    for output, sources in zip(view.outputs, output_sources(view)):
        publish = next(piece for piece in applied.pieces[Key('workflow_output', None, output.name)]
                       if isinstance(piece, Publish))
        refs = [found.ref for found in sources if isinstance(found, Through)]
        channel = source(refs[0]) if refs else 'channel.value([])'
        if publish.floats:
            channel += '.map { sophios_value -> sophiosNumber(sophios_value) }'
        channels.append(channel)
        depths.append(str(publish.depth))
    spelled = ', '.join(groovy.string(names[output.name]) for output in view.outputs)
    marker = groovy.string(f'{OUTPUT_MARKER} ')
    return [f'    sophios_outputs = {row(channels)}',
            f'    sophios_outputs.flatMap {{ sophios_values -> sophiosPublished(sophios_values, [{spelled}], '
            f'[{", ".join(depths)}]) }}',
            f'        .view {{ sophios_record -> {marker} + groovy.json.JsonOutput.toJson(sophios_record) }}']
