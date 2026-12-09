cwlVersion: v1.2
class: Workflow
inputs:
  any: {type: Any, default: 42}
  union: {type: [int, string], default: 12}
  file: {type: File, default: {class: File, basename: note.txt, contents: hello}}
outputs:
  any_out: {type: Any, outputSource: any}
  union_out: {type: [int, string], outputSource: union}
  file_out: {type: File, outputSource: file}
steps: []
