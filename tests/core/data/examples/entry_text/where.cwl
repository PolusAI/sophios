cwlVersion: v1.2
class: CommandLineTool
doc: Print where.txt, an entry whose text is the basename of f.
requirements:
  InitialWorkDirRequirement:
    listing:
    - {entryname: where.txt, entry: $(inputs.f.basename)}
baseCommand: [cat, where.txt]
inputs:
  f: File
stdout: out.txt
outputs:
  out: {type: File, outputBinding: {glob: out.txt}}
