cwlVersion: v1.2
class: CommandLineTool
doc: Echo a word and a ratio.
baseCommand: echo
inputs:
  word: {type: string, inputBinding: {position: 1}}
  ratio: {type: float, inputBinding: {position: 2}}
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
