cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
$namespaces:
  edam: https://edamontology.org/
inputs:
  file:
    type: File
    inputBinding: { position: 1 }
  name:
    type: string
    inputBinding: { position: 2 }
outputs:
  file:
    type: File
    format: edam:format_2330
    outputBinding: { glob: $(inputs.name) }
