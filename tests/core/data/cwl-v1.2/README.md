# CWL v1.2 conformance workflows

Copied unchanged from https://github.com/common-workflow-language/cwl-v1.2 at
`979083396fee912fca8ef778174216d317338a00`, with the `tests/` layout kept so relative references
resolve. Licensed under the Apache License 2.0 (`LICENSE.txt` in that repository).

`cases.yaml` names twelve entries of its `conformance_tests.yaml`: plain `class: Workflow`
documents (one packed `$graph` with a `main` Workflow), none of which needs a container.
`tests/properties/doors/test_cwl_door.py` runs each job against the original document and compares its outputs
with both the multi-file and embedded forms emitted by Sophios. Two documents of our own sit beside
`cases.yaml`: `kept_defaults.cwl` (defaults the wrapper must keep optional) and `input_named_main.cwl`
(an input with the name the wrapper's step used to take). A root
`class: Workflow` is one step that calls the document the importer loaded.
