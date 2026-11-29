cwlVersion: v1.2
class: CommandLineTool
doc: Echo a list of words, [d] unless a step gives one.
baseCommand: echo
inputs:
  words: {type: 'string[]', default: [d], inputBinding: {position: 1}}
outputs: {}
