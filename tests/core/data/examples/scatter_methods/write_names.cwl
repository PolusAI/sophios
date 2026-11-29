cwlVersion: v1.2
class: CommandLineTool
doc: Write each name to a file of its own, <name>.txt, in one task.
baseCommand: [sh, -c, 'for name; do echo "$name" > "$name.txt"; done', sh]
inputs:
  names:
    type: string[]
    inputBinding: {position: 1}
outputs:
  files:
    type: File[]
    outputBinding: {glob: '*.txt'}
