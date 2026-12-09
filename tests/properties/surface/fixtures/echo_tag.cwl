cwlVersion: v1.2
class: CommandLineTool
baseCommand: [echo]
inputs:
  msg:
    type: string
    inputBinding:
      position: 1
outputs:
  out:
    type: stdout
stdout: echo_tag.txt
