cwlVersion: v1.2
class: CommandLineTool
id: out_report
baseCommand: ls
inputs:
  data:
    type: Directory
    inputBinding:
      position: 1
outputs:
  out:
    type: File
    outputBinding:
      glob: report.txt
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.data)
