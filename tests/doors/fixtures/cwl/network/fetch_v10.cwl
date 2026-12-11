cwlVersion: v1.0
class: CommandLineTool
baseCommand: [curl, -sO]
inputs:
  url:
    type: string
    inputBinding: { position: 1 }
outputs:
  page: { type: stdout }
stdout: page.html
