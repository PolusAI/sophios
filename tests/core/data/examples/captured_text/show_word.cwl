cwlVersion: v1.2
class: CommandLineTool
doc: Print the word, as [word], into shown.txt.
baseCommand: [printf, '[%s]']
inputs:
  word: {type: string, inputBinding: {position: 1}}
outputs:
  shown: stdout
stdout: shown.txt
