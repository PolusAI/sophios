cwlVersion: v1.2
class: CommandLineTool
doc: Make each file named; give every .txt file, and the first.
baseCommand: touch
inputs:
  names:
    type: string[]
    inputBinding: {position: 1}
outputs:
  all:
    type: File[]
    outputBinding: {glob: '*.txt'}
  first:
    type: File
    outputBinding: {glob: '*.txt', outputEval: '$(self[0])'}
