cwlVersion: v1.2
class: CommandLineTool
doc: An unquoted argument with no value.
requirements:
  ShellCommandRequirement: {}
baseCommand: echo
arguments:
- {position: 1, shellQuote: false}
inputs: {}
outputs: {}
