nextflow.enable.dsl = 2

process SAY {
    output:
    path 'o.txt'

    script:
    """
    echo 'é' > o.txt
    """
}

workflow {
    SAY()
}
