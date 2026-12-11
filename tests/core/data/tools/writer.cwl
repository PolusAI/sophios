cwlVersion: v1.2
class: CommandLineTool
id: writer
baseCommand: touch
inputs:
  out:
    type: Directory
    inputBinding:
      position: 1
  model:
    type: File
    inputBinding:
      position: 2
outputs:
  out:
    type: Directory
    outputBinding:
      glob: $(inputs.out.basename)
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.out)
    writable: true
- class: InlineJavascriptRequirement
