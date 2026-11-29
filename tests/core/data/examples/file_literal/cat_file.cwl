cwlVersion: v1.2
class: CommandLineTool
doc: Print a file.
baseCommand: cat
inputs:
  f: {type: File, inputBinding: {position: 1}}
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
