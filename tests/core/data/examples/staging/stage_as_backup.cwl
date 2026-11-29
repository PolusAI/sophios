cwlVersion: v1.2
class: CommandLineTool
doc: Stage the source under its basename and .bak, and give what `*.bak` matches.
requirements:
  InitialWorkDirRequirement:
    listing:
    - {entry: $(inputs.source), entryname: $(inputs.source.basename).bak}
baseCommand: 'true'
inputs:
  source: File
outputs:
  backups:
    type: File[]
    outputBinding: {glob: '*.bak'}
