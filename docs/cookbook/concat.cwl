cwlVersion: v1.2
class: CommandLineTool
baseCommand: cat
inputs:
  files:
    type: File[]
    inputBinding:
      position: 1
outputs:
  joined:
    type: File
    outputBinding:
      glob: joined.txt
stdout: joined.txt
