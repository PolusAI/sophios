cwlVersion: v1.2
class: CommandLineTool
doc: Copy the file to part_1.txt when it reads kept; else exit 1 and write nothing.
baseCommand: [sh, -c, 'grep -q kept "$0" || exit 1; cp "$0" part_1.txt']
inputs:
  file:
    type: File
    inputBinding: {position: 1}
outputs:
  parts:
    type: File[]
    outputBinding: {glob: part_*.txt}
