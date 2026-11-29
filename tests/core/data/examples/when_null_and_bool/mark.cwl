cwlVersion: v1.2
class: CommandLineTool
doc: Print ran to ran.txt; its inputs are read only by the condition of its step.
baseCommand: [echo, ran]
inputs:
  flag: {type: boolean, default: true}
  n: {type: int, default: 0}
  s: {type: string, default: ''}
  f: {type: float, default: 0.0}
  maybe: int?
stdout: ran.txt
outputs:
  ran:
    type: File
    outputBinding: {glob: ran.txt}
