cwlVersion: v1.2
class: CommandLineTool
doc: >-
  A containerized command each of whose words can vanish: a flag's prefix, an optional input, an empty list and a
  binding whose value is a flag. CWL then runs the image's CMD.
requirements:
  DockerRequirement: {dockerPull: 'debian:bookworm-slim'}
arguments:
- {valueFrom: $(inputs.flag), prefix: --flag}
- $(inputs.opt)
- {valueFrom: $(inputs.words)}
inputs:
  flag: boolean
  opt: string?
  words: string[]
  x: {type: string, inputBinding: {valueFrom: $(inputs.flag), prefix: -f}}
outputs: {}
