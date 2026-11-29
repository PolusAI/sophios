cwlVersion: v1.2
class: CommandLineTool
doc: Write the word to made.txt and exit 1 for `failed`; for `lost`, exit 2 and write nothing.
baseCommand: [sh, -c, 'if [ "$0" = lost ]; then exit 2; fi; echo "$0" > made.txt; [ "$0" != failed ]']
inputs:
  word:
    type: string
    inputBinding: {position: 1}
outputs:
  made:
    type: File
    outputBinding: {glob: made.txt}
