cwlVersion: v1.2
class: CommandLineTool
id: out_dir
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
- class: InlineJavascriptRequirement
