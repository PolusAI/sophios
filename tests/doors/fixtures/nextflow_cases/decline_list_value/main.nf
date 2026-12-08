nextflow.enable.dsl = 2

params.xs = ['a', 'b']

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
    made = P(Channel.value(params.xs))

    publish:
    result = made
}

output {
    result { }
}
