cwlVersion: v1.2
class: CommandLineTool
doc: An input bound with separate false and no prefix, which cwltool refuses.
baseCommand: echo
inputs:
  word: {type: string, inputBinding: {separate: false}}
outputs: {}
