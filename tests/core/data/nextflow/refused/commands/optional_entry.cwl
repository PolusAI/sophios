cwlVersion: v1.2
class: CommandLineTool
doc: Write the note an optional input holds to note.txt, then echo.
baseCommand: [echo, ran]
requirements:
  InitialWorkDirRequirement:
    listing:
    - {entryname: note.txt, entry: $(inputs.note)}
inputs:
  note: string?
outputs: {}
