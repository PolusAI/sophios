cwlVersion: v1.2
class: CommandLineTool
doc: Print each word the bindings make as [word] into prefixes.txt.
baseCommand: [printf, '[%s]']
arguments:
- {position: 10, prefix: -w, separate: false, valueFrom: $(inputs.sa)}    # a whole list joined to no prefix
inputs:
  s: {type: string, inputBinding: {position: 1, prefix: ''}}               # an empty prefix is an empty word
  t: {type: string, inputBinding: {position: 2, prefix: ' '}}              # a blank one is a word
  a: {type: 'string[]', inputBinding: {position: 3, prefix: ''}}
  b: {type: 'string[]', inputBinding: {position: 4, prefix: ' '}}
  f: {type: boolean, inputBinding: {position: 5, prefix: ' '}}
  j: {type: string, inputBinding: {position: 6, prefix: '', separate: false}}
  o: {type: 'string?', inputBinding: {position: 7, prefix: ''}}
  sa: {type: 'string[]', inputBinding: {position: 8, prefix: -a, separate: false}}
  n: {type: 'int[]', inputBinding: {position: 9, prefix: -n=, separate: false, valueFrom: $(inputs.n)}}
stdout: prefixes.txt
outputs:
  result:
    type: File
    outputBinding: {glob: prefixes.txt}
