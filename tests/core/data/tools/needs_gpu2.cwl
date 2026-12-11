cwlVersion: v1.2
class: CommandLineTool
id: needs_gpu2
baseCommand: cat
inputs:
  source:
    type: File
    inputBinding:
      position: 1
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
stdout: out.txt
hints:
- class: cwltool:CUDARequirement
  cudaVersionMin: '11.4'
  cudaComputeCapability: '3.0'
  cudaDeviceCountMin: 2
$namespaces:
  cwltool: http://commonwl.org/cwltool#
