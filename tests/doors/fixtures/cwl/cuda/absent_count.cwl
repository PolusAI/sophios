cwlVersion: v1.2
class: CommandLineTool
$namespaces:
  cwltool: http://commonwl.org/cwltool#
baseCommand: ["true"]
hints:
  - class: cwltool:CUDARequirement
    cudaVersionMin: "12.6"
    cudaComputeCapability: "3.0"
inputs: []
outputs: []
