nextflow.enable.types = true

process NEED_INT {
    input:
    n: Integer

    output:
    out_s: String = stdout()

    script:
    """
    printf '%s' '${n}'
    """
}

workflow {
    main:
    NEED_INT('not_an_int')
}
