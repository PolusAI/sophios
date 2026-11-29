cwlVersion: v1.2
class: CommandLineTool
doc: Write result.txt into the output folder it is given, staged writable, and give the folder back.
requirements:
  InlineJavascriptRequirement: {}
  InitialWorkDirRequirement:
    listing:
    - entry: $(inputs.out_dir)
      writable: true
baseCommand: [sh, -c, 'printf written > "$2/result.txt"', fill]
inputs:
  out_dir:
    type: Directory
    inputBinding: {position: 1, prefix: --outDir}
outputs:
  filled:
    type: Directory
    outputBinding: {glob: $(inputs.out_dir.basename)}
