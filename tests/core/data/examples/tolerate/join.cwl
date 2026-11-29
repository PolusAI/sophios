cwlVersion: v1.2
class: CommandLineTool
doc: Print the files to joined.txt.
baseCommand: cat
inputs:
  files:
    type: File[]
    inputBinding: {position: 1}
stdout: joined.txt
outputs:
  joined:
    type: File
    outputBinding: {glob: joined.txt}
