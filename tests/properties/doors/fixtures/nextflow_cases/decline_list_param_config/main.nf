nextflow.enable.dsl = 2

process P {
    input:
    val xs

    output:
    path 'out.txt'

    script:
    """
    echo "${xs}" > out.txt
    """
}

workflow {
    main:
    made = P(params.xs)

    publish:
    result = made
}

output {
    result { }
}
