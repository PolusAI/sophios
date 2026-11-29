cwlVersion: v1.2
class: CommandLineTool
doc: Print one word in brackets.
baseCommand: [sh, -c, 'printf "[%s]" "$@"', sh]
inputs:
  word: {type: string, inputBinding: {position: 1}}
stdout: out.txt
outputs:
  line: {type: File, outputBinding: {glob: out.txt}}
