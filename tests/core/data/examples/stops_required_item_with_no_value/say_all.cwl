cwlVersion: v1.2
class: CommandLineTool
doc: Print each word of a list in brackets.
baseCommand: [sh, -c, 'printf "[%s]" "$@"', sh]
inputs:
  words: {type: 'string[]', inputBinding: {position: 1}}
stdout: out.txt
outputs:
  line: {type: File, outputBinding: {glob: out.txt}}
