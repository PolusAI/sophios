cwlVersion: v1.2
class: CommandLineTool
baseCommand: [cat]
inputs:
  file:
    type: File
    inputBinding: { position: 1 }
outputs:
  output:
    type: stdout
stdout: output
