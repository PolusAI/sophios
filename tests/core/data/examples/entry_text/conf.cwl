cwlVersion: v1.2
class: CommandLineTool
doc: Print conf.txt and lead.txt, entries whose text holds the name, each with its whitespace as written.
requirements:
  InitialWorkDirRequirement:
    listing:
    - entryname: conf.txt
      entry: |
        name=$(inputs.name)
        done
    - {entryname: lead.txt, entry: "  indented $(inputs.name)"}
baseCommand: [cat, conf.txt, lead.txt]
inputs:
  name: string
stdout: all.txt
outputs:
  all: {type: File, outputBinding: {glob: all.txt}}
