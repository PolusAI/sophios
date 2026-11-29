cwlVersion: v1.2
class: CommandLineTool
doc: Echo a word.
baseCommand: echo
inputs:
  word: {type: string, inputBinding: {position: 1}}
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
