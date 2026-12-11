cwlVersion: v1.2
class: CommandLineTool
id: needs_ram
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
  ramMax: 300
