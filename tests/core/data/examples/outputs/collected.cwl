cwlVersion: v1.2
class: CommandLineTool
doc: >-
  Write a.txt, b.txt, o.txt and the folders d1 and d2; give the text of the first .txt file, o.txt with and without
  loadContents false, and the folders.
baseCommand: [sh, -c, 'echo first > a.txt; echo second > b.txt; echo o > o.txt; mkdir d1 d2; touch d1/in1 d2/in2']
inputs: {}
outputs:
  first_text:
    type: string
    outputBinding: {glob: '*.txt', loadContents: true, outputEval: '$(self[0].contents)'}
  unloaded:
    type: File
    outputBinding: {glob: o.txt, loadContents: false}
  unloaded_first:
    type: File
    outputBinding: {glob: o.txt, loadContents: false, outputEval: '$(self[0])'}
  folders:
    type: Directory[]
    outputBinding: {glob: 'd?'}
