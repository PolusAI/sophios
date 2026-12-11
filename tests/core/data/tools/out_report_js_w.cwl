cwlVersion: v1.2
class: CommandLineTool
id: out_report_js_w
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
      glob: $(inputs.data.basename)/report.txt
requirements:
- class: InitialWorkDirRequirement
  listing:
  - entry: $(inputs.data)
    writable: true
- class: InlineJavascriptRequirement
