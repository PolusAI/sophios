nextflow.enable.dsl = 2

params.prefix = 'nf'

process GROOVY_ONLY {
    input:
    val pfx

    output:
    path 'groovy_out.txt'

    script:
    def extra = task.ext.args ?: 'OPAQUE'
    def upper = pfx.toString().toUpperCase()
    """
    printf '%s:%s' '${upper}' '${extra}' > groovy_out.txt
    """
}

workflow {
    main:
    out_ch = GROOVY_ONLY(params.prefix)

    publish:
    result_file = out_ch
}

output {
    result_file { }
}
