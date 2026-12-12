cwlVersion: v1.2
class: CommandLineTool
id: ok
baseCommand: 'true'
inputs: {}
outputs:
  out:
    type: File
    outputBinding:
      glob: out.txt
stdout: out.txt
