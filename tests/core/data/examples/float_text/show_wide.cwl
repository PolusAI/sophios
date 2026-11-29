cwlVersion: v1.2
class: CommandLineTool
doc: Print each long and double, one a line, to wide.txt.
baseCommand: printf
arguments: [{position: 0, valueFrom: '%s\n'}]
inputs:
  a_long:
    type: long
    inputBinding: {position: 1}
  longs:
    type: long[]
    inputBinding: {position: 2}
  doubles:
    type: double[]
    inputBinding: {position: 3}
stdout: wide.txt
outputs:
  shown:
    type: File
    outputBinding: {glob: wide.txt}
