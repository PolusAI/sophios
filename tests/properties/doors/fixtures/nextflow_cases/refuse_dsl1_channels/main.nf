Channel.from(1, 2).into { ch_a; ch_b }

process OLD_CHAN {
    input:
    val x from ch_a

    output:
    stdout into ch_out

    """
    echo $x
    """
}
