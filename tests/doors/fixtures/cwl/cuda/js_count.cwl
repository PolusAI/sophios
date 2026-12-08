cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
requirements:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "12.6"
    cudaComputeCapability: "3.0"
    cudaDeviceCountMin: $(inputs.n)
inputs:
  - id: n
    type: long
outputs: []
