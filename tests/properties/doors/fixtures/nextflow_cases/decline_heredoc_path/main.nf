nextflow.enable.dsl = 2

params.reads = 'data/f1.txt'

process B {
    input:
    path f

    output:
    path 'total.len'

    script:
    """
    cat > total.len <<EOF
    name=${f}
    EOF
    """
}

workflow {
    main:
    made = B(file(params.reads))

    publish:
    result = made
}

output {
    result { }
}
