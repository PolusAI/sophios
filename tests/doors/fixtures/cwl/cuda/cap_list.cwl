cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
requirements:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "12.6"
    cudaComputeCapability: ["7.5", "8.0"]
    cudaDeviceCountMin: 1
inputs: []
outputs: []
