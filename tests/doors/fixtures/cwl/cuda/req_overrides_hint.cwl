cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
hints:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "11.0"
    cudaComputeCapability: "3.0"
    cudaDeviceCountMin: 1
requirements:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "12.6"
    cudaComputeCapability: "8.0"
    cudaDeviceCountMin: 3
inputs: []
outputs: []
