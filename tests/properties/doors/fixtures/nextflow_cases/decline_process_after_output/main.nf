nextflow.enable.dsl = 2

params.prefix = 'nf'

process A {
    input:
    val pfx
    output:
    path 'a.txt'
    script:
    def upper = pfx.toString().toUpperCase()
    """
    printf '%s' '${upper}' > a.txt
    """
}

workflow {
    main:
    def junk = [1,2].collect { it * 2 }
    a = A(params.prefix)
    q = Q(a)

    publish:
    res = q
}

output {
    res { }
}

process Q {
    input:
    path f
    output:
    path 'q.txt'
    script:
    """
    cat $f > q.txt; echo q >> q.txt
    """
}
