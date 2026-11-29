cwlVersion: v1.2
class: CommandLineTool
doc: Write a word to the file the input names.
baseCommand: [echo, escaped]
inputs:
  name: string
stdout: $(inputs.name)
outputs: {}
