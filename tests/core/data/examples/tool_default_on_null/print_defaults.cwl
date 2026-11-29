cwlVersion: v1.2
class: CommandLineTool
doc: Print each word the defaults of inputs the step does not bind make, then the word it binds, as [word].
baseCommand: [printf, '[%s]']
inputs:
  words: {type: 'string[]', default: [a, b], inputBinding: {position: 1}}
  nums: {type: 'int[]', default: [1, 2], inputBinding: {position: 2, prefix: -n}}
  ratio: {type: float, default: 0.5, inputBinding: {position: 3}}
  flag: {type: boolean, default: true, inputBinding: {position: 4, prefix: -f}}
  whole: {type: float, default: 2, inputBinding: {position: 5}}
  word: {type: string, default: 5, inputBinding: {position: 6}}
outputs:
  printed: stdout
stdout: printed.txt
