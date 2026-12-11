cwlVersion: v1.2
class: CommandLineTool
id: fail
baseCommand:
- sh
- -c
- exit 3
inputs: {}
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
stdout: out.txt
