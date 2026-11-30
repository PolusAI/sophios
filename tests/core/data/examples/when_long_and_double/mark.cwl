cwlVersion: v1.2
class: CommandLineTool
doc: Print ran to ran.txt; its inputs are read only by the condition of its step.
baseCommand: [echo, ran]
inputs:
  n: {type: long, default: 0}
  d: {type: double, default: 0.0}
stdout: ran.txt
outputs:
  ran:
    type: File
    outputBinding: {glob: ran.txt}
