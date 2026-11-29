cwlVersion: v1.2
class: CommandLineTool
doc: >-
  Print each word bindings with a valueFrom, an empty prefix, an argument at position true and an enum read inside
  text make, one per line.
baseCommand: [printf, '%s\n']
arguments:
- {position: true, valueFrom: second}                  # true sorts as 1
- {position: 0, valueFrom: first}
- {position: 9, valueFrom: '>>', shellQuote: false}    # quoted all the same: there is no ShellCommandRequirement
- {position: 10, valueFrom: mode-$(inputs.mode)}
inputs:
  other: boolean
  aliased: {type: boolean, inputBinding: {position: 2, prefix: --aliased, valueFrom: $(inputs.other)}}
  literal: {type: boolean, inputBinding: {position: 3, prefix: --literal, valueFrom: 'true'}}
  absent: {type: 'string?', inputBinding: {position: 4, prefix: --absent, valueFrom: $(inputs.other)}}
  quiet: {type: boolean, inputBinding: {position: 5, prefix: ''}}
  words: {type: 'string[]', inputBinding: {position: 6, prefix: --words, valueFrom: $(inputs.words)}}
  none: {type: 'string[]', inputBinding: {position: 7, prefix: --none, valueFrom: lit}}
  empty: {type: 'string[]', inputBinding: {position: 8, prefix: --empty, valueFrom: $(inputs.empty)}}
  mode: {type: {type: enum, symbols: [fast, slow]}}
stdout: value_from.txt
outputs:
  result:
    type: File
    outputBinding: {glob: value_from.txt}
