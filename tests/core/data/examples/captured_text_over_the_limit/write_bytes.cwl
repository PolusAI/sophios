cwlVersion: v1.2
class: CommandLineTool
doc: Write `size` bytes of the letter a to big.txt.
baseCommand: [sh, -c, 'head -c "$0" /dev/zero | tr "\0" a > big.txt']
inputs:
  size:
    type: int
    inputBinding: {position: 1}
outputs:
  big:
    type: File
    outputBinding: {glob: big.txt}
