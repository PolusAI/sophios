cwlVersion: v1.2
class: CommandLineTool
doc: Make the folder kept holding inner.txt; give the folder, and the file inside it.
baseCommand: [sh, -c, 'mkdir kept && echo kept > kept/inner.txt']
inputs: {}
outputs:
  kept:
    type: Directory
    outputBinding: {glob: kept}
  held:
    type: File
    outputBinding: {glob: kept/inner.txt}
