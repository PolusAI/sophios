cwlVersion: v1.2
class: CommandLineTool
doc: Print the double n into said.txt.
baseCommand: [printf, '%s']
inputs:
  n: {type: double, inputBinding: {position: 1}}
outputs:
  said: stdout
stdout: said.txt
