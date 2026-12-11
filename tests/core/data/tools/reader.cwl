cwlVersion: v1.2
class: CommandLineTool
id: reader
baseCommand: cat
inputs:
  file:
    type: File
    inputBinding:
      position: 1
outputs: {}
