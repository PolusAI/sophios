cwlVersion: v1.2
class: CommandLineTool
id: keep
baseCommand:
- sh
- -c
- mkdir kept && echo kept > kept/out.txt
inputs: {}
outputs:
  kept:
    type: Directory
    outputBinding:
      glob: kept
  held:
    type: File
    outputBinding:
      glob: kept/out.txt
