cwlVersion: v1.2
class: CommandLineTool
doc: Write .hidden.txt and shown.txt; give what a pattern with a leading dot, a star and a name after ./ match.
baseCommand: [sh, -c, "echo h > .hidden.txt; echo v > shown.txt"]
inputs: {}
outputs:
  hidden:
    type: File[]
    outputBinding: {glob: '.h*'}
  shown:
    type: File[]
    outputBinding: {glob: '*'}
  dotted:
    type: File
    outputBinding: {glob: ./shown.txt}
