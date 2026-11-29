cwlVersion: v1.2
class: CommandLineTool
doc: Echo one word, whose default is a list.
baseCommand: echo
inputs:
  word: {type: string, default: [a, b], inputBinding: {position: 1}}
outputs: {}
