cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
$namespaces:
  edam: https://edamontology.org/
inputs:
  left:
    type: File
    inputBinding: { position: 1 }
  right:
    type: File
    inputBinding: { position: 2 }
  name:
    type: string
    inputBinding: { position: 3 }
outputs:
  file:
    type: File
    format: edam:format_2330
    outputBinding: { glob: $(inputs.name) }
