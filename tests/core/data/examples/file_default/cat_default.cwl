cwlVersion: v1.2
class: CommandLineTool
doc: Print a file, by default default.txt.
baseCommand: cat
inputs:
  f: {type: File, default: {class: File, location: default.txt}, inputBinding: {position: 1}}
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
