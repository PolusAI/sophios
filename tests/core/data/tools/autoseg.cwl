cwlVersion: v1.2
class: CommandLineTool
id: ichnaea_segmentation
inputs:
  input:
    type: Directory
    inputBinding:
      prefix: --inpDir
      position: 1
  output:
    type: Directory
    inputBinding:
      prefix: --outDir
      position: 2
  model:
    type: Directory
outputs:
  output:
    type: Directory
    outputBinding:
      glob: $(inputs.output.basename)
requirements:
- class: DockerRequirement
  dockerPull: vjaganat90/ichnaea-segmentation-plugin:devn
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.output)
    writable: true
  - entry: $(inputs.model)
    entryname: models
- class: ResourceRequirement
  coresMin: 4
  ramMin: 64000
- class: InlineJavascriptRequirement
hints:
- class: cwltool:CUDARequirement
  cudaVersionMin: '12.6'
  cudaComputeCapability: '3.0'
  cudaDeviceCountMin: 1
$namespaces:
  cwltool: http://commonwl.org/cwltool#
