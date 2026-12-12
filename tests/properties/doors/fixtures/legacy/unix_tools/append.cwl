cwlVersion: v1.2
class: CommandLineTool
baseCommand: [sh, -c, 'printf "%s\n" "$1" >> "$2"', --]
requirements:
  InitialWorkDirRequirement:
    listing:
      - entry: $(inputs.file)
        writable: true
inputs:
  str:
    type: string
    inputBinding: { position: 1 }
  file:
    type: File
    inputBinding:
      position: 2
      valueFrom: $(inputs.file.basename)
outputs:
  file:
    type: File
    outputBinding: { glob: $(inputs.file.basename) }
