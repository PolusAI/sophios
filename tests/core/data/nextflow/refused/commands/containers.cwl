cwlVersion: v1.2
class: CommandLineTool
doc: An image to build.
requirements:
  DockerRequirement: {dockerPull: alpine, dockerFile: FROM alpine}
baseCommand: 'true'
inputs: {}
outputs: {}
