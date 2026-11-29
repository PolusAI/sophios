cwlVersion: v1.2
class: CommandLineTool
doc: >-
  Print each file the listing makes, as name=text: entries that are a whole number, boolean, float and string, text
  holding them, an enum and an absent optional, names made of a value or holding a space, a quote, a dollar, a dash,
  a star or a brace, and written files of such names.
requirements:
  InitialWorkDirRequirement:
    listing:
    - {entryname: n.txt, entry: $(inputs.n)}
    - {entryname: b.txt, entry: $(inputs.b)}
    - {entryname: x.txt, entry: $(inputs.x)}
    - {entryname: s.txt, entry: $(inputs.s)}
    - {entryname: $(inputs.s).conf, entry: "n=$(inputs.n) b=$(inputs.b) x=$(inputs.x) e=$(inputs.e)\n"}
    - {entryname: "my file's $x.txt", entry: 'o=$(inputs.o)'}
    - {entryname: ' ', entry: blank}
    - {entryname: '-n', entry: dash}
    - {entryname: 'a*b.txt', entry: star}
    - {entryname: 'q"{.txt', entry: 'say "hi" {x}'}
    - {class: File, basename: 'a b.txt', contents: spaced}
    - {class: File, basename: "it's $v.txt", contents: quoted}
baseCommand: [sh, -c, 'LC_ALL=C; export LC_ALL; for f in *; do [ "$f" = listing.txt ] || printf "%s=%s\n" "$f" "$(cat -- "$f")"; done']
inputs:
  n: int
  b: boolean
  x: float
  s: string
  e: {type: {type: enum, symbols: [slow, fast]}}
  o: string?
stdout: listing.txt
outputs:
  all: {type: File, outputBinding: {glob: listing.txt}}
