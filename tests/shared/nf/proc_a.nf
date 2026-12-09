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
