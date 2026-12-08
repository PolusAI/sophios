nextflow.enable.dsl = 2

// Shapes that lift because of nextflow.config: the project's shell, a container set by an exact `withName`,
// and cpus, memory, time and env. A plain config line loses to the process's own line, which loses to `withName`.

process CONFIG_SHELL {
    output:
    path 'config_shell.txt'

    script:
    """
    set -o | grep pipefail > config_shell.txt
    """
}

process SELECTED {
    input:
    val word

    output:
    path 'selector_container.txt'

    script:
    """
    echo ${word} > selector_container.txt
    """
}

process CONFIG_NEEDS {
    output:
    path 'config_needs.txt'

    script:
    """
    echo ${task.cpus} ${task.memory.toMega()} \$GREETING > config_needs.txt
    """
}

process OWN_CPUS {
    cpus 1

    output:
    path 'own_cpus.txt'

    script:
    """
    echo ${task.cpus} > own_cpus.txt
    """
}

process NAMED_CPUS {
    cpus 1

    output:
    path 'named_cpus.txt'

    script:
    """
    echo ${task.cpus} > named_cpus.txt
    """
}

workflow {
    main:
    shell = CONFIG_SHELL()
    picked = SELECTED('hi')
    needs = CONFIG_NEEDS()
    own = OWN_CPUS()
    named = NAMED_CPUS()

    publish:
    config_shell = shell
    selector_container = picked
    config_needs = needs
    own_cpus = own
    named_cpus = named
}

output {
    config_shell { }
    selector_container { }
    config_needs { }
    own_cpus { }
    named_cpus { }
}
