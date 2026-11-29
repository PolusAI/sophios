cwlVersion: v1.2
class: CommandLineTool
doc: Print the word to word.txt.
baseCommand: echo
inputs:
  word:
    type: string
    inputBinding: {position: 1}
stdout: word.txt
outputs:
  said:
    type: File
    outputBinding: {glob: word.txt}
