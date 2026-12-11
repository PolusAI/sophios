cwlVersion: v1.2
class: CommandLineTool
id: list_dir
baseCommand: ls
inputs:
  source:
    type: Directory
    inputBinding:
      position: 1
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
stdout: out.txt
