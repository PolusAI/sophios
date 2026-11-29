cwlVersion: v1.2
class: CommandLineTool
doc: Write the word into sub/told.txt; give the file in the subfolder.
baseCommand: [sh, -c, 'mkdir sub && echo "$0" > sub/told.txt']
inputs:
  word:
    type: string
    inputBinding: {position: 1}
outputs:
  told:
    type: File
    outputBinding: {glob: sub/told.txt}
