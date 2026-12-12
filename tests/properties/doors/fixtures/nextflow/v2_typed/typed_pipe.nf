nextflow.enable.types = true

params {
    input_file: Path
    tag: String = 'v2'
    threads: Integer = 1
}

process ANNOTATE {
    cpus 1

    input:
    src: Path
    tag: String
    n: Integer

    output:
    annotated: Path = file('annotated.txt')
    summary: String = stdout()

    script:
    """
    printf '%s:%s:' '${tag}' '${n}' > annotated.txt
    cat ${src} >> annotated.txt
    printf 'cpus=${task.cpus}'
    """
}

workflow {
    main:
    res = ANNOTATE(params.input_file, params.tag, params.threads)

    publish:
    annotated = res.annotated
    summary = res.summary
}

output {
    annotated: Path { }
    summary: String { }
}
