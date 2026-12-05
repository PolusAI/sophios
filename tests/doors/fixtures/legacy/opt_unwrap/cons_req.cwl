cwlVersion: v1.2
class: CommandLineTool
baseCommand: "true"
inputs:
  req_f:
    type: File
    inputBinding: { position: 1 }
outputs:
  done:
    type: stdout
stdout: done.txt
