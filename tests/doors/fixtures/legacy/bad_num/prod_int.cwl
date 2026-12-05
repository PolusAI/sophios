cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
requirements:
  InlineJavascriptRequirement: {}
inputs: {}
outputs:
  n:
    type: int
    outputBinding: { outputEval: "$(1)" }
