nextflow.enable.dsl = 2

params.prefix = 'item'

process TAG_ONE {
    input:
    val word
    val pfx

    output:
    stdout emit: tagged

    script:
    """
    printf '%s-%s' "${pfx}" "${word}"
    """
}

workflow {
    main:
    ch_words = Channel.of('alpha', 'beta', 'gamma')
    step_out = TAG_ONE(ch_words, params.prefix)

    publish:
    items = step_out.tagged
}

output {
    items { }
}
