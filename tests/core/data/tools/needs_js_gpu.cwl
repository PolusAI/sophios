cwlVersion: v1.2
class: CommandLineTool
id: needs_js_gpu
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
requirements:
- class: ResourceRequirement
  coresMin: $(inputs.source.size)
hints:
- class: cwltool:CUDARequirement
  cudaVersionMin: '11.4'
  cudaComputeCapability: '3.0'
$namespaces:
  cwltool: http://commonwl.org/cwltool#
