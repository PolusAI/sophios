nextflow.enable.dsl = 2

include { MAKE_MSG; UPPER_FILE as TO_UPPER } from './modules/text_ops.nf'

params.greeting = 'hello'

workflow {
    main:
    m = MAKE_MSG(params.greeting, params.repeats)
    u = TO_UPPER(m.txt)

    publish:
    final_file = u.res
    log_out = m.log_txt
}

output {
    final_file { }
    log_out { }
}
