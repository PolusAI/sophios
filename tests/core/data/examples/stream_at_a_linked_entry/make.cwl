cwlVersion: v1.2
class: CommandLineTool
doc: Write made to out.txt.
baseCommand: [sh, -c, 'echo made > out.txt']
inputs: {}
outputs:
  o: {type: File, outputBinding: {glob: out.txt}}
