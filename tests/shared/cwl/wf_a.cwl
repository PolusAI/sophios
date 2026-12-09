cwlVersion: v1.2
class: Workflow
inputs:
  message: string
outputs:
  stdout:
    type: File
    outputSource: say/stdout
steps:
  say:
    run: clt_a.cwl
    in:
      message: message
    out: [stdout]
