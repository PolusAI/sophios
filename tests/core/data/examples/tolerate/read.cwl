cwlVersion: v1.2
class: CommandLineTool
doc: Print the file to read.txt.
baseCommand: cat
inputs:
  file:
    type: File
    inputBinding: {position: 1}
stdout: read.txt
outputs:
  read:
    type: File
    outputBinding: {glob: read.txt}
