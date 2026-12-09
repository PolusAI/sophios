nextflow.enable.dsl = 2

process P {
    output:
    path 'out.txt'

    script:
    """
    #!/usr/bin/env python3
    import subprocess; subprocess.run(['greet.sh', 'hi'], check=True)
    """
}

workflow {
    main:
    made = P()

    publish:
    result = made
}

output {
    result { }
}
