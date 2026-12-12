nextflow.enable.dsl = 2

process SAY {
    input:
    val msg

    output:
    path 'msg.txt', emit: txt

    script:
    """
    printf '%s\n' "${msg}" > msg.txt
    """
}

workflow {
    main:
    res = SAY(params.msg)

    publish:
    txt = res.txt
}

output {
    txt { }
}
