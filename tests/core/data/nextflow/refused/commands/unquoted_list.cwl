cwlVersion: v1.2
class: CommandLineTool
doc: A list bound with shellQuote false, whose items cwltool quotes and only whose prefix it leaves as written.
requirements:
  ShellCommandRequirement: {}
baseCommand: echo
inputs:
  a: {type: 'string[]', inputBinding: {position: 1, prefix: '-p;', shellQuote: false}}
outputs: {}
