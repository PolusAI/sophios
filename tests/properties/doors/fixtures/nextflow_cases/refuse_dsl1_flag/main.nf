nextflow.enable.dsl = 1

process LEGACY_ECHO {
    output:
    stdout

    script:
    """
    echo legacy
    """
}
