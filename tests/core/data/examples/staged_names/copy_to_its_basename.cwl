cwlVersion: v1.2
class: CommandLineTool
doc: Copy source to a file of its own basename.
baseCommand: cat
stdout: $(inputs.source.basename)
inputs:
  source: {type: File, inputBinding: {position: 1}}
outputs:
  out: {type: File, outputBinding: {glob: $(inputs.source.basename)}}
