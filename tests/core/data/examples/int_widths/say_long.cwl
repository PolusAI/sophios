cwlVersion: v1.2
class: CommandLineTool
doc: Print the 64-bit integer n into said.txt.
baseCommand: [printf, '%s']
inputs:
  n: {type: long, inputBinding: {position: 1}}
outputs:
  said: stdout
stdout: said.txt
