cwlVersion: v1.2
class: CommandLineTool
baseCommand: touch
inputs:
  filename:
    type: string
    inputBinding: { position: 1 }
outputs:
  file:
    type: File
    outputBinding: { glob: $(inputs.filename) }
