cwlVersion: v1.2
class: CommandLineTool
doc: Stage f under its own basename and write changed to stdout, out.txt, the name f is linked under.
requirements:
  InitialWorkDirRequirement: {listing: [$(inputs.f)]}
baseCommand: [echo, changed]
inputs:
  f: File
stdout: out.txt
outputs:
  o: {type: File, outputBinding: {glob: out.txt}}
