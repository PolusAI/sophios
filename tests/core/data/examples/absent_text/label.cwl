cwlVersion: v1.2
class: CommandLineTool
doc: Print each word in brackets; inputs with no value are read inside text.
requirements:
  EnvVarRequirement:
    envDef: {LABEL: x-$(inputs.unbound)}
baseCommand: [sh, -c, 'printf "[%s]" "$LABEL" "$@"', sh]
arguments:
- {position: 10, valueFrom: --label=$(inputs.flag)}
- {position: 12, valueFrom: name-$(inputs.unbound).txt}
- $(inputs.unbound)
inputs:
  flag: {type: 'boolean?', inputBinding: {prefix: --verbose}}
  unbound: string?
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
