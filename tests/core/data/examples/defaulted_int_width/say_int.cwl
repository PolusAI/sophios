cwlVersion: v1.2
class: CommandLineTool
doc: Print the 32-bit integer n into said.txt.
baseCommand: [printf, '%s']
inputs:
  n: {type: int, inputBinding: {position: 1}}
outputs:
  said: stdout
stdout: said.txt
