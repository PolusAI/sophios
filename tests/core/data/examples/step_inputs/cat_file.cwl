cwlVersion: v1.2
class: CommandLineTool
doc: Print the file into out.txt.
baseCommand: cat
inputs:
  source:
    type: File
    inputBinding: {position: 1}
stdout: out.txt
outputs:
  line:
    type: File
    outputBinding: {glob: out.txt}
