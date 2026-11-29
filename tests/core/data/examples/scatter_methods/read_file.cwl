cwlVersion: v1.2
class: CommandLineTool
doc: Print the file, then a line of its own, to read.txt.
baseCommand: [sh, -c, 'cat -- "$0"; echo read']
inputs:
  file:
    type: File
    inputBinding: {position: 1}
stdout: read.txt
outputs:
  read:
    type: File
    outputBinding: {glob: read.txt}
