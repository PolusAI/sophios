"""The workflow outputs: each copied into the run's `-output-dir` as a CWL run places it, then either recorded on
standard output as `sophios-output` and the JSON of its name and value, which is what a local run reads back, or
published by the `output {}` block, whose JSON a compute service reads back."""
from collections.abc import Mapping
from typing import Final

from ...ir.backdoor import AppliedView, Key
from ...ir.resolved import OutputRef, Through, output_sources
from . import groovy
from .pieces import Piece, Publish
from .workflow import Wiring, row

#: What starts the line that records a workflow output.
OUTPUT_MARKER: Final = 'sophios-output'
#: The value channel of the list of each workflow output's name and value, once all are copied.
_COPIED: Final = 'sophios_copied'


def copied(applied: AppliedView[Piece], names: Mapping[str, str], wiring: Wiring, named: bool) -> list[str]:
    """The entry workflow's lines that copy every workflow output once all are made, each output by its identifier in
    `names`, its value the channel `wiring` gives of where it comes from through every call; each File and Directory
    also gives its own name as its `basename` where `named`."""
    view = applied.view
    if not view.outputs:
        return []
    channels: list[str] = []
    depths: list[str] = []
    nones: list[str] = []
    for output, sources in zip(view.outputs, output_sources(view)):
        publish = next(piece for piece in applied.pieces[Key('workflow_output', None, output.name)]
                       if isinstance(piece, Publish))
        refs = [found.ref for found in sources if isinstance(found, Through)]
        channel = wiring.source(refs[0]) if refs else 'channel.value([])'
        if publish.floats:
            channel += '.map { sophios_value -> sophiosNumber(sophios_value) }'
        channels.append(channel)
        depths.append(str(publish.depth))
        if view.policy.partial_failure and refs and isinstance(refs[0], OutputRef):
            # Under partial failure an output of one task that holds no file is none, as cwltool makes it.
            nones.append(str(wiring.none_levels(refs[0])))
        else:
            nones.append(str(publish.depth))
    spelled = ', '.join(groovy.string(names[output.name]) for output in view.outputs)
    flag = 'true' if named else 'false'
    return [f'    sophios_outputs = {row(channels)}.toList()',
            f'    {_COPIED} = sophios_outputs.map {{ sophios_rows -> sophiosPublished(sophios_rows[0], [{spelled}], '
            f'[{", ".join(depths)}], [{", ".join(nones)}], {flag}) }}']


def recorded(names: Mapping[str, str]) -> list[str]:
    """The entry workflow's lines that record each copied output on standard output, each on a line of its own
    whatever mode Nextflow prints its log in."""
    if not names:
        return []
    marker = groovy.string(f'{OUTPUT_MARKER} ')
    return [f'    {_COPIED}.flatMap {{ sophios_records -> sophios_records }}',
            f'        .subscribe {{ sophios_record ->',
            f'            println({marker} + groovy.json.JsonOutput.toJson(sophios_record)) }}']


def declared(names: Mapping[str, str]) -> tuple[list[str], str | None]:
    """The entry workflow's `publish:` section, which publishes each copied output under its identifier, and the
    `output {}` block that declares them; none for a workflow with no output. A null leaves its channel empty, which
    Nextflow publishes as null."""
    if not names:
        return [], None
    lines = ['    publish:']
    for index, name in enumerate(names.values()):
        lines.append(f'    {name} = {_COPIED}.filter {{ sophios_records -> sophios_records[{index}][1] != null }}'
                     f'.map {{ sophios_records -> sophios_records[{index}][1] }}')
    block = '\n'.join(['output {', *(f'    {name} {{ }}' for name in names.values()), '}'])
    return lines, block
