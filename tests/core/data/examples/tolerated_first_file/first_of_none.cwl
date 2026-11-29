cwlVersion: v1.2
class: CommandLineTool
doc: Exit 1 and write nothing, although the first file matching made.txt is declared.
baseCommand: [sh, -c, exit 1]
inputs: {}
outputs:
  first:
    type: File
    outputBinding:
      glob: made.txt
      outputEval: $(self[0])
