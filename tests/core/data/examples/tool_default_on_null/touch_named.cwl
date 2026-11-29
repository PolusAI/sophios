cwlVersion: v1.2
class: CommandLineTool
doc: Make the file the name names, its default where it is null, and give the file the glob of the name matches.
baseCommand: touch
inputs:
  name: {type: 'string?', default: made.txt, inputBinding: {position: 1}}
outputs:
  made:
    type: File
    outputBinding: {glob: $(inputs.name)}
