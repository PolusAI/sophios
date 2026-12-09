process META_PROC {
    tag "${meta.id}"

    input:
    tuple val(meta), path(src), path(opt_cfg)

    output:
    tuple val(meta), path("${meta.id}.txt"), emit: report
    path "${meta.id}.extra", emit: extra, optional: true
    tuple val("${task.process}"), val('helper'), eval('printf "1.0"'), emit: versions, topic: versions

    when:
    task.ext.when == null || task.ext.when

    script:
    def cfg_tag = opt_cfg ? ":cfg" : ""
    """
    helper_upper.sh "${src}" > "${meta.id}.txt"
    printf '%s' "${cfg_tag}" >> "${meta.id}.txt"
    """
}
