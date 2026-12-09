cwlVersion: v1.2
class: CommandLineTool
requirements:
  InlineJavascriptRequirement: {}
baseCommand: echo
inputs:
  tag:
    type: string
    inputBinding:
      position: 1
      valueFrom: ${ return inputs.tag; }
outputs:
  done:
    type: stdout
stdout: js.txt
