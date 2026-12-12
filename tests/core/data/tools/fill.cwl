cwlVersion: v1.2
class: CommandLineTool
id: fill
baseCommand:
- sh
- -c
- echo filled > "$0/made.txt"
inputs:
  output:
    type: Directory
    inputBinding:
      position: 1
outputs:
  output:
    type: Directory
    outputBinding:
      glob: $(inputs.output.basename)
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.output)
    writable: true
- class: InlineJavascriptRequirement
