cwlVersion: v1.2
class: CommandLineTool
doc: Write a.txt of one line and b.txt of 65537 bytes, and give the text of the first .txt file.
baseCommand: [sh, -c, 'echo first > a.txt; head -c 65537 /dev/zero | tr "\0" b > b.txt']
inputs: {}
outputs:
  text:
    type: string
    outputBinding: {glob: '*.txt', loadContents: true, outputEval: '$(self[0].contents)'}
