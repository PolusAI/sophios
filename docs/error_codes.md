# Error codes

Every problem Sophios reports has a code, such as `E203`. This page lists
them all, with what each means and how to fix it. `sophios --explain E203`
prints the same row at the terminal.

A message reads:

```text
greeting.wic:6:18: error [E203] Unknown input 'file_name' Fix: Allowed: filename.
```

It gives the file, the line and the column, then `error`, the code, what is
wrong, and after `Fix:` what to change. Under `--diagnostics json` each
message is one line of JSON instead. A message that says `note` instead of
`error` tells you something and stops nothing.

The first digit of a code says when Sophios found the problem:

| Code | Found when |
|---|---|
| `E1xx` | reading the file: is it well formed, and does every file it names exist? |
| `E2xx` | checking the workflow: is every name given once and before its use, every type right, every required input given? |
| `E3xx` | writing for the [target](words.md#target): can the target say every step? |
| `E4xx` | checking this machine, before a run: container engine, files, folders, programs |
| `E5xx` | the run itself |

Sophios reports every problem of one kind before it stops, and does not go
on to the next kind. So a file with a misspelled key (`E102`) shows no type
errors until the key is fixed. [Checks and errors](checks-and-errors.md)
shows how to read a message and fix it, kind by kind.

`E208` is a note about a connection the old format guessed; it appears only
for files in the old format ([Moving from the old format](old-format.md)).

## Every code

<!-- error-code-table -->
