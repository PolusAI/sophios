cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
hints:
  - class: cwltool:CUDARequirement
    cudaDeviceCountMin: 4
inputs: []
outputs: []
