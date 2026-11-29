cwlVersion: v1.2
class: CommandLineTool
doc: Print inner.txt of each folder, in order, to out.txt.
baseCommand: [sh, -c, 'for p; do cat -- "$p/inner.txt"; done', sh]
inputs:
  sources:
    type: Directory[]
    inputBinding: {position: 1}
stdout: out.txt
outputs:
  out:
    type: File
    outputBinding: {glob: out.txt}
