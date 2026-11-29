cwlVersion: v1.2
class: CommandLineTool
doc: Print a file.
baseCommand: cat
inputs:
  file: {type: File, inputBinding: {position: 1}}
outputs: {}
