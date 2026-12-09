process CUSTOM_UPPER {
    input:
    path src
    val suffix
    output:
    path 'upper.txt', emit: result
    script:
    """
    tr 'a-z' 'A-Z' < '${src}' > upper.txt
    printf ':%s' '${suffix}' >> upper.txt
    """
}
