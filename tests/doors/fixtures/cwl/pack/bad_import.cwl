cwlVersion: v1.2
class: CommandLineTool
baseCommand: [echo]
requirements:
  SchemaDefRequirement:
    types:
      - $import: malformed.yml
inputs:
  msg:
    type: string
    inputBinding: {position: 1}
outputs:
  out:
    type: stdout
stdout: out.txt
