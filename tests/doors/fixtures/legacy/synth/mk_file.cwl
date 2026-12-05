cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
$namespaces:
  edam: https://edamontology.org/
inputs:
  name:
    type: string
    inputBinding: { position: 1 }
outputs:
  file:
    type: File
    format: edam:format_2330
    outputBinding: { glob: $(inputs.name) }
