cwlVersion: v1.2
class: CommandLineTool
doc: Write nothing.
baseCommand: 'true'
inputs: {}
outputs:
  made:
    type: File?
    outputBinding: {glob: made.txt}
