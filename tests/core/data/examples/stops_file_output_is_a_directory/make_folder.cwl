cwlVersion: v1.2
class: CommandLineTool
doc: Make the directory d, although the File d is declared.
baseCommand: [mkdir, d]
inputs: {}
outputs:
  result:
    type: File
    outputBinding: {glob: d}
