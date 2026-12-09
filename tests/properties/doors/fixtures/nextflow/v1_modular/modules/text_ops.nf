process MAKE_MSG {
    cpus 1
    memory '256 MB'

    input:
    val msg
    val count

    output:
    path 'msg.txt', emit: txt
    stdout emit: log_txt

    script:
    """
    printf '%s:%s' "${msg}" "${count}" > msg.txt
    printf 'ok'
    """
}

process UPPER_FILE {
    input:
    path src, stageAs: 'staged_in.txt'

    output:
    path 'upper.txt', emit: res

    script:
    """
    tr 'a-z' 'A-Z' < staged_in.txt > upper.txt
    """
}
