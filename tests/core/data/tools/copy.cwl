cwlVersion: v1.2
class: CommandLineTool
id: copy
baseCommand: cat
inputs:
  source:
    type: File
    inputBinding:
      position: 1
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
stdout: out.txt
