cwlVersion: v1.2
class: CommandLineTool
doc: Read the staged entry on stdin by its path, and write stderr to a file named after its basename.
requirements:
  InitialWorkDirRequirement:
    listing:
    - $(inputs.source)
baseCommand: [sh, -c, 'cat; echo read >&2']
inputs:
  source: File
stdin: $(inputs.source.path)
stdout: out.txt
stderr: $(inputs.source.basename).log
outputs:
  result:
    type: File
    outputBinding: {glob: out.txt}
  errors:
    type: File
    outputBinding: {glob: $(inputs.source.basename).log}
