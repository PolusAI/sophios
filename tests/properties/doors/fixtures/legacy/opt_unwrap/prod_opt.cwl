cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
inputs: {}
outputs:
  maybe_f:
    type: File?
    outputBinding: { glob: a.txt }
