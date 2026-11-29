cwlVersion: v1.2
class: CommandLineTool
doc: Print the variables X and Y into vars.txt.
baseCommand: [sh, -c, 'echo "X=$X Y=$Y"']
inputs: {}
stdout: vars.txt
outputs:
  vars: {type: File, outputBinding: {glob: vars.txt}}
