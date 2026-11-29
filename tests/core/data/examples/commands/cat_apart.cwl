cwlVersion: v1.2
class: CommandLineTool
doc: Print a list of files and then one file, the second input named like a stage folder of the first's items.
baseCommand: cat
inputs:
  source: {type: 'File[]', inputBinding: {position: 1}}
  source_1: {type: File, inputBinding: {position: 2}}
stdout: apart.txt
outputs:
  result:
    type: File
    outputBinding: {glob: apart.txt}
