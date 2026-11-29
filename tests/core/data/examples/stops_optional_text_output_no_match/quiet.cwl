cwlVersion: v1.2
class: CommandLineTool
doc: Write nothing, although the text of missing.txt is declared.
baseCommand: 'true'
inputs: {}
outputs:
  text:
    type: string?
    outputBinding:
      glob: missing.txt
      loadContents: true
      outputEval: $(self[0].contents)
