cwlVersion: v1.2
class: CommandLineTool
doc: Print four variables made of a File's basename, a number, an enum and a boolean into environment.txt.
requirements:
  EnvVarRequirement:
    envDef: {A: $(inputs.f.basename), B: pre-$(inputs.n)-post, C: $(inputs.e), D: 'b=$(inputs.b)'}
baseCommand: [sh, -c, 'echo "$A|$B|$C|$D"']
inputs:
  f: File
  n: int
  e: {type: {type: enum, symbols: [slow, fast]}}
  b: boolean
stdout: environment.txt
outputs:
  result:
    type: File
    outputBinding: {glob: environment.txt}
