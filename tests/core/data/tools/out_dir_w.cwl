cwlVersion: v1.2
class: CommandLineTool
id: out_dir_w
baseCommand: ls
inputs:
  data:
    type: Directory
    inputBinding:
      position: 1
outputs:
  out:
    type: Directory
    outputBinding:
      glob: $(inputs.data.basename)
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.data)
    writable: true
- class: InlineJavascriptRequirement
