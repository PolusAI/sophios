cwlVersion: v1.2
class: CommandLineTool
id: count_files
baseCommand:
- sh
- -c
- ls "$0" | wc -l | tr -d " " > n.txt
inputs:
  data:
    type: Directory
    inputBinding:
      position: 1
outputs:
  n:
    type: File
    outputBinding:
      glob: n.txt
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.data)
    writable: true
