cwlVersion: v1.2
class: CommandLineTool
doc: Print each float, one a line, to the file named after `name`.
requirements:
  InlineJavascriptRequirement: {}
baseCommand: printf
arguments: [{position: 0, valueFrom: '%s\n'}]
inputs:
  xs:
    type: float[]
    inputBinding: {position: 1}
  one:
    type: float
    inputBinding: {position: 2, prefix: '--one=', separate: false}
  name: float
stdout: $(inputs.name).txt
outputs:
  shown:
    type: File
    outputBinding: {glob: $(inputs.name).txt}
