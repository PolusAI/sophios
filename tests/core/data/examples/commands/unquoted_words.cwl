cwlVersion: v1.2
class: CommandLineTool
doc: Echo words left unquoted, an input's value with its prefix among them, so the shell runs what they say.
requirements:
  ShellCommandRequirement: {}
baseCommand: echo
arguments:
- {position: 1, valueFrom: $(inputs.message), shellQuote: false}
- {position: 2, valueFrom: '[$UNSET]', shellQuote: false}
- {position: 3, valueFrom: '\$(echo substituted)', shellQuote: false}
inputs:
  message: string
  more: {type: string, inputBinding: {position: 4, prefix: '; echo', shellQuote: false}}
stdout: unquoted.txt
outputs:
  result:
    type: File
    outputBinding: {glob: unquoted.txt}
