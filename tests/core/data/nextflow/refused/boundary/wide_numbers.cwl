cwlVersion: v1.2
class: CommandLineTool
doc: A long as an output, which no glob collects.
baseCommand: echo
inputs: {}
outputs:
  long_out: {type: long, outputBinding: {glob: out.txt}}
