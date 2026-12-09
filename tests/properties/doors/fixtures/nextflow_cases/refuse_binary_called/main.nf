nextflow.enable.dsl = 2

process P {
    input:
    val word

    output:
    path 'out.txt'

    script:
    """
    compiled.bin ${word} > out.txt
    """
}

workflow {
    main:
    done = P('hi')

    publish:
    result = done
}

output {
    result { }
}
