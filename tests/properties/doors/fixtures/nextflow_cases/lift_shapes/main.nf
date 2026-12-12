nextflow.enable.dsl = 2

// One chain per shape that lifts; each publishes under its own output name.
// bin/compiled.bin is not text and no process calls it, so the project still lifts.

params.words = 'a b'
params.phrase = 'one two'
params.word = 'hello'
params.reads = 'data/*.txt'
params.all_reads = 'data/*.txt'

process BARE_VAL_WORDS {
    input:
    val x

    output:
    path 'bare_val_words.txt'

    script:
    """
    printf '[%s]' ${x} > bare_val_words.txt
    """
}

process BIN_PROGRAM {
    input:
    val x

    output:
    path 'bin_program.txt'

    script:
    """
    greet.sh '${x}' > bin_program.txt
    """
}

process MAKE_LETTER {
    input:
    val x

    output:
    path "${x}.txt", emit: txt

    script:
    """
    echo ${x} > ${x}.txt
    """
}

process COUNT_COLLECTED {
    input:
    path files

    output:
    path 'collect.txt'

    script:
    """
    cat ${files} | wc -l > collect.txt
    """
}

process COUNT_GATHERED {
    input:
    path files

    output:
    path 'collect_variable.txt'

    script:
    """
    cat ${files} | wc -l > collect_variable.txt
    """
}

process COMMENT_QUOTE {
    input:
    val x

    output:
    path 'comment_quote.txt'

    script:
    """
    # don't split
    echo ${x} > comment_quote.txt
    """
}

process FILE_GLOB_PARAM {
    input:
    path f

    output:
    path 'file_glob_param.len'

    script:
    """
    cat ${f} | wc -c > file_glob_param.len
    """
}

process GLOB_PARAM {
    input:
    path f

    output:
    path "${f.baseName}.len"

    script:
    """
    wc -c < ${f} > ${f.baseName}.len
    """
}

process HEREDOC {
    input:
    val x

    output:
    path 'heredoc.txt'

    script:
    """
    cat > heredoc.txt <<EOF
    name=${x}
    EOF
    """
}

process INDENTED_HEREDOC {
    output:
    path 'indented_heredoc_a.txt'
    path 'indented_heredoc_b.txt'

    script:
    """
    cat <<EOF > indented_heredoc_a.txt
    body
    EOF
    echo done > indented_heredoc_b.txt
    """
}

process MEMORY_DIRECTIVE {
    memory '1 GB'

    input:
    val word

    output:
    path 'memory_directive.txt'

    script:
    """
    echo ${word} ${task.memory.toMega()} > memory_directive.txt
    """
}

process NAME_WITH_SPACE {
    output:
    path 'a b.txt'

    script:
    """
    echo hello > 'a b.txt'
    """
}

process COUNT_SPACED {
    input:
    path f

    output:
    path 'path_with_space.txt'

    script:
    """
    wc -c < ${f} | tr -d ' ' > path_with_space.txt
    """
}

process PIPE_FIRST_FAILS {
    output:
    path 'pipe_first_fails.txt'

    script:
    """
    false | echo ok > pipe_first_fails.txt
    """
}

process SHEBANG_NO_VALUES {
    output:
    path 'shebang_no_values.txt'

    script:
    """
    #!/usr/bin/env python3
    open('shebang_no_values.txt', 'w').write('hi')
    """
}

process SHEBANG_PYTHON {
    input:
    val x

    output:
    path 'shebang_python.txt'

    script:
    """
    #!/usr/bin/env python3
    open('shebang_python.txt', 'w').write('hi ${x}')
    """
}

process ONE_LETTER {
    input:
    val x

    output:
    path "${x}.txt"

    script:
    """
    echo ${x} > ${x}.txt
    """
}

process COPY_ONE {
    input:
    path f

    output:
    path 'single_output_chain.txt'

    script:
    """
    cat ${f} > single_output_chain.txt
    """
}

process SHOUT {
    input:
    val word

    output:
    path 'shout.txt'

    script:
    """
    echo ${word} | tr a-z A-Z > shout.txt
    """
}

process WRAP {
    input:
    path text

    output:
    path 'two_step.txt'

    script:
    """
    echo "[\$(cat ${text})]" > two_step.txt
    """
}

workflow {
    main:
    split = BARE_VAL_WORDS(params.words)
    greeted = BIN_PROGRAM('world')
    letters = MAKE_LETTER(Channel.of('x', 'y', 'z'))
    counted = COUNT_COLLECTED(letters.txt.collect())
    gathered = letters.txt.collect()
    recounted = COUNT_GATHERED(gathered.view())
    quoted = COMMENT_QUOTE(params.phrase)
    total = FILE_GLOB_PARAM(file(params.all_reads))
    lengths = GLOB_PARAM(Channel.fromPath(params.reads))
    named = HEREDOC(params.phrase)
    docs = INDENTED_HEREDOC()
    sized = MEMORY_DIRECTIVE('x')
    spaced = NAME_WITH_SPACE()
    spaced_count = COUNT_SPACED(spaced)
    piped = PIPE_FIRST_FAILS()
    plain = SHEBANG_NO_VALUES()
    scripted = SHEBANG_PYTHON(params.phrase)
    ONE_LETTER(Channel.of('x'))
    copied = COPY_ONE(ONE_LETTER.out)
    shouted = SHOUT(params.word)
    wrapped = WRAP(shouted)

    publish:
    bare_val_words = split
    bin_program = greeted
    collect = counted
    collect_variable = recounted
    comment_quote = quoted
    file_glob_param = total
    glob_param = lengths
    heredoc = named
    indented_heredoc_first = docs[0]
    indented_heredoc_second = docs[1]
    memory_directive = sized
    path_with_space = spaced_count
    pipe_first_fails = piped
    shebang_no_values = plain
    shebang_python = scripted
    single_output_chain = copied
    two_step = wrapped
}

output {
    bare_val_words { }
    bin_program { }
    collect { }
    collect_variable { }
    comment_quote { }
    file_glob_param { }
    glob_param { }
    heredoc { }
    indented_heredoc_first { }
    indented_heredoc_second { }
    memory_directive { }
    path_with_space { }
    pipe_first_fails { }
    shebang_no_values { }
    shebang_python { }
    single_output_chain { }
    two_step { }
}
