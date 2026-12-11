cwlVersion: v1.2
class: CommandLineTool
id: say
baseCommand: echo
stdout: out.txt
inputs:
  word:
    type: string
    inputBinding:
      position: 1
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
