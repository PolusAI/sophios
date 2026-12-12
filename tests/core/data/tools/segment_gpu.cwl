cwlVersion: v1.2
class: CommandLineTool
id: segment_gpu
baseCommand:
- cp
- -RL
arguments:
- valueFrom: models
  position: 2
inputs:
  input:
    type: Directory
    inputBinding:
      position: 1
  output:
    type: Directory
    inputBinding:
      position: 3
  model:
    type: Directory
outputs:
  output:
    type: Directory
    outputBinding:
      glob: $(inputs.output.basename)
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.output)
    writable: true
  - entry: $(inputs.model)
    entryname: models
- class: DockerRequirement
  dockerPull: debian:bookworm-slim
- class: InlineJavascriptRequirement
hints:
- class: cwltool:CUDARequirement
  cudaVersionMin: '12.6'
  cudaComputeCapability: '3.0'
  cudaDeviceCountMin: 1
$namespaces:
  cwltool: http://commonwl.org/cwltool#
