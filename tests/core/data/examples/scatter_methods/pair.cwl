cwlVersion: v1.2
class: CommandLineTool
doc: Print first-second to out.txt, the task for a sleeping a while first, so the tasks of a step finish out of order.
baseCommand: [sh, -c, 'if [ "$0" = a ]; then sleep 0.5; fi; printf %s-%s "$0" "$1"']
inputs:
  first:
    type: string
    inputBinding: {position: 1}
  second:
    type: string
    inputBinding: {position: 2}
stdout: out.txt
outputs:
  line:
    type: File
    outputBinding: {glob: out.txt}
