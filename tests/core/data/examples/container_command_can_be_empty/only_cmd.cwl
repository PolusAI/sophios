cwlVersion: v1.2
class: CommandLineTool
doc: A containerized tool with no command line, so its image runs its CMD.
requirements:
  DockerRequirement: {dockerPull: 'debian:bookworm-slim'}
inputs:
  verbose: {type: 'boolean?', inputBinding: {prefix: --verbose}}
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
