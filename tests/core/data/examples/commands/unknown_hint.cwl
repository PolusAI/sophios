cwlVersion: v1.2
class: CommandLineTool
doc: Print ran into hinted.txt, under a hint of a class no runner reads, and asking for a fraction of a core and of a MiB.
requirements:
  ResourceRequirement: {coresMin: 1.5, ramMin: 100.5}
hints:
- {class: SomethingElse, level: 3}
baseCommand: [echo, ran]
stdout: hinted.txt
inputs: {}
outputs:
  result:
    type: File
    outputBinding: {glob: hinted.txt}
