cwlVersion: v1.2
class: CommandLineTool
requirements:
  InlineJavascriptRequirement: {}
baseCommand: [echo]
inputs:
  count:
    type: int
    inputBinding:
      position: 1
      valueFrom: $(inputs.count + 1)
outputs:
  result:
    type: stdout
stdout: out.txt
