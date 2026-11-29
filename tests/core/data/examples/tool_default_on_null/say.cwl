cwlVersion: v1.2
class: CommandLineTool
doc: Echo the word, its default where it is null.
baseCommand: echo
inputs:
  word: {type: 'string?', default: fallback, inputBinding: {position: 1}}
outputs:
  said: stdout
stdout: said.txt
