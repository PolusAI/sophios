cwlVersion: v1.2
class: CommandLineTool
doc: A stdout written through the link the entry stages its input under, into the input.
requirements:
  InitialWorkDirRequirement: {listing: [$(inputs.source)]}
baseCommand: 'true'
stdout: $(inputs.source.basename)
inputs:
  source: File
outputs: {}
