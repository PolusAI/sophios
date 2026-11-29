cwlVersion: v1.2
class: CommandLineTool
doc: Print each file of `item`, then `last`, to out.txt.
baseCommand: cat
inputs:
  item:
    type: File[]
    inputBinding: {position: 1}
  last:
    type: File
    inputBinding: {position: 2}
stdout: out.txt
outputs:
  result:
    type: File
    outputBinding: {glob: out.txt}
