nextflow.enable.dsl = 2

process A {
    input:
    val x

    output:
    path "${x}.txt"

    script:
    """
    echo ${x} > ${x}.txt
    """
}

process B {
    input:
    val y

    output:
    path 'out.txt'

    script:
    """
    echo "got ${y}" > out.txt
    """
}

workflow {
    main:
    made = B(A(Channel.of('x', 'y')))

    publish:
    result = made
}

output {
    result { }
}
