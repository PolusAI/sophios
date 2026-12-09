cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
hints:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "  "
    cudaComputeCapability: "3.0"
    cudaDeviceCountMin: 1
inputs: []
outputs: []
