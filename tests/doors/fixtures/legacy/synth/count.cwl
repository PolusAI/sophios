cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
requirements:
  InlineJavascriptRequirement: {}
inputs:
  file:
    type: File
    inputBinding: { position: 1 }
outputs:
  n:
    type: int
    outputBinding: { outputEval: "$(1)" }
