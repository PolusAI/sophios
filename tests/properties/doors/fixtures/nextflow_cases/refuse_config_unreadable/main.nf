nextflow.enable.dsl = 2

// The config beside this script does not parse, so the import cannot know what it sets.

process HELLO {
    output:
    path 'hello.txt'

    script:
    """
    echo hello > hello.txt
    """
}

workflow {
    main:
    made = HELLO()

    publish:
    hello = made
}

output {
    hello { }
}
