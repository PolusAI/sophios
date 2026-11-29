cwlVersion: v1.2
class: CommandLineTool
doc: Make no file; `logs` collects every .log there is.
baseCommand: 'true'
inputs: {}
outputs:
  logs:
    type: File[]
    outputBinding: {glob: '*.log'}
