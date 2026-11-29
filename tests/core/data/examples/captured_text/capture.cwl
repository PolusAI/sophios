cwlVersion: v1.2
class: CommandLineTool
doc: Copy the file to out.txt and give its text.
requirements:
  InlineJavascriptRequirement: {}
baseCommand: cp
arguments: [{position: 2, valueFrom: out.txt}]
inputs:
  source:
    type: File
    inputBinding: {position: 1}
outputs:
  text:
    type: string
    outputBinding: {glob: out.txt, loadContents: true, outputEval: '$(self[0].contents)'}
