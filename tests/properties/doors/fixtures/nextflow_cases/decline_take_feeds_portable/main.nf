nextflow.enable.dsl = 2

process MK {
    output:
    path 'm.txt'
    script:
    """
    echo hello > m.txt
    """
}

process UP {
    input:
    path f
    output:
    path 'u.txt'
    script:
    """
    tr a-z A-Z < ${f} > u.txt
    """
}

workflow SUB {
    take:
    f

    main:
    def junk = [1, 2].collect { it * 2 }
    u = UP(f)

    emit:
    out = u
}

workflow {
    main:
    m = MK()
    s = SUB(m)

    publish:
    res = s.out
}

output {
    res { }
}
