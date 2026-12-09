cwlVersion: v1.2
class: Workflow
inputs: { msg: string }
outputs:
  out: { type: File, outputSource: s/out-file }
steps:
  s:
    run: my-tool.cwl
    in: { msg: msg }
    out: [out-file]
