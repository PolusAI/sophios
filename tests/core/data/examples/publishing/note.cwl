cwlVersion: v1.2
class: CommandLineTool
doc: Print a note; give it as a file and as its text, and an optional file it never writes.
requirements:
  InlineJavascriptRequirement: {}
baseCommand: [echo, noted]
inputs: {}
stdout: note.txt
outputs:
  note:
    type: File
    outputBinding: {glob: note.txt}
  text:
    type: string
    outputBinding: {glob: note.txt, loadContents: true, outputEval: '$(self[0].contents)'}
  absent:
    type: File?
    outputBinding: {glob: absent.txt}
