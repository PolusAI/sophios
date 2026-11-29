cwlVersion: v1.2
class: CommandLineTool
doc: Print how many arguments the optional File gives, its prefix and its path, or none.
baseCommand: [sh, -c, 'echo "count $#"', sh]
inputs:
  f: {type: 'File?', inputBinding: {prefix: --file}}
stdout: count.txt
outputs:
  counted: {type: File, outputBinding: {glob: count.txt}}
