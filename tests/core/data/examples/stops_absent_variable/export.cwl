cwlVersion: v1.2
class: CommandLineTool
doc: Export an optional input that has no value.
requirements:
  EnvVarRequirement:
    envDef: {EXPORTED: $(inputs.exported)}
baseCommand: 'true'
inputs:
  exported: string?
outputs: {}
