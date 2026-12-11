cwlVersion: v1.2
class: CommandLineTool
baseCommand: [echo]
requirements:
  SchemaDefRequirement:
    types:
      $import: valid_schema.yml
  InitialWorkDirRequirement:
    listing:
      - entryname: note.txt
        entry:
          $include: frag.txt
inputs:
  msg:
    type: string
    inputBinding: {position: 1}
outputs:
  out:
    type: stdout
stdout: out.txt
