cwlVersion: v1.2
class: CommandLineTool
doc: Print each file, in order, to out.txt.
baseCommand: [sh, -c, 'for p; do cat -- "$p"; done', sh]
inputs:
  sources:
    type: File[]
    inputBinding: {position: 1}
stdout: out.txt
outputs:
  out:
    type: File
    outputBinding: {glob: out.txt}
