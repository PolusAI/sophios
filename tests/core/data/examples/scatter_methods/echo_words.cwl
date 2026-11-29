cwlVersion: v1.2
class: CommandLineTool
doc: Print the words on one line of words.txt.
baseCommand: echo
inputs:
  words:
    type: string[]
    inputBinding: {position: 1}
stdout: words.txt
outputs:
  said:
    type: File
    outputBinding: {glob: words.txt}
