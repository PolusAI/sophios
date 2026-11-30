cwlVersion: v1.2
class: CommandLineTool
doc: Print the float n into said.txt.
baseCommand: [printf, '%s']
inputs:
  n: {type: float, inputBinding: {position: 1}}
outputs:
  said: stdout
stdout: said.txt
