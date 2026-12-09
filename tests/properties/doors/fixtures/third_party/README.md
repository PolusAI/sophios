# Verbatim Third-Party CWL and Nextflow Fixtures

All `.cwl` and `.nf` tool, module, subworkflow, and pipeline files in this directory are copied
byte-for-byte unmodified from their upstream open-source repositories:

- `common-workflow-library/bio-cwl-tools` (Apache-2.0)
- `nextflow-io/training` (Apache-2.0 / CC-BY-4.0)
- `nextflow-io/rnaseq-nf` (Apache-2.0)
- `nf-core/modules` (MIT)

| Local Path | Upstream Repo | Commit | Upstream Path | SHA-256 (prefix) |
|---|---|---|---|---|
| `bio_cwl_tools/cutadapt-paired.cwl` | `common-workflow-library/bio-cwl-tools` | `810495363e` | `cutadapt/cutadapt-paired.cwl` | `5175ebbaf09d13a0` |
| `bio_cwl_tools/fastqc_2.cwl` | `common-workflow-library/bio-cwl-tools` | `810495363e` | `fastqc/fastqc_2.cwl` | `6d411dc57a1afa63` |
| `bio_cwl_tools/samtools_faidx.cwl` | `common-workflow-library/bio-cwl-tools` | `810495363e` | `samtools/samtools_faidx.cwl` | `ce1075e62ca55fb0` |
| `bio_cwl_tools/samtools_index.cwl` | `common-workflow-library/bio-cwl-tools` | `810495363e` | `samtools/samtools_index.cwl` | `45a74a84c336e453` |
| `bio_cwl_tools/deeptools_plotCoverage.cwl` | `common-workflow-library/bio-cwl-tools` | `810495363e` | `deeptools/deeptools_plotCoverage.cwl` | `c267a3699f761010` |
| `seqera_training/hisat2_align.nf` | `nextflow-io/training` | `93e3bfb0e8` | `nf4-science/rnaseq/solutions/part3/modules/hisat2_align.nf` | `4ff1ad9867fb0332` |
| `seqera_training/hisat2_align_pe.nf` | `nextflow-io/training` | `93e3bfb0e8` | `nf4-science/rnaseq/solutions/part3/modules/hisat2_align_pe.nf` | `955630de59e1f885` |
| `seqera_training/trim_galore.nf` | `nextflow-io/training` | `93e3bfb0e8` | `nf4-science/rnaseq/solutions/part3/modules/trim_galore.nf` | `24d7507219d70fef` |
| `rnaseq_nf/main.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `main.nf` | `3a8834338908a55a` |
| `rnaseq_nf/nextflow.config` | `nextflow-io/rnaseq-nf` | `53377cff87` | `nextflow.config` | `7af725c157a9263b` |
| `rnaseq_nf/modules/rnaseq.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `modules/rnaseq.nf` | `d0da90d6541aa564` |
| `rnaseq_nf/modules/index/main.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `modules/index/main.nf` | `11330419b2b396f0` |
| `rnaseq_nf/modules/quant/main.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `modules/quant/main.nf` | `1eb9f9f7aeec7e73` |
| `rnaseq_nf/modules/fastqc/main.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `modules/fastqc/main.nf` | `e4e82d84d6ba47b8` |
| `rnaseq_nf/modules/multiqc/main.nf` | `nextflow-io/rnaseq-nf` | `53377cff87` | `modules/multiqc/main.nf` | `aa4fad22eada4977` |
| `rnaseq_nf/bin/fastqc.sh.upstream` | `nextflow-io/rnaseq-nf` | `53377cff87` | `bin/fastqc.sh` | `ce7530c70adeb5d8` |
| `rnaseq_nf/multiqc/multiqc_config.yaml` | `nextflow-io/rnaseq-nf` | `53377cff87` | `multiqc/multiqc_config.yaml` | `bb608b80d97d32fb` |
| `nf_core/modules/nf-core/fastqc/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/fastqc/main.nf` | `2148cffef8d1aea5` |
| `nf_core/modules/nf-core/multiqc/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/multiqc/main.nf` | `eb8e224e5b64f718` |
| `nf_core/modules/nf-core/samtools/sort/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/samtools/sort/main.nf` | `2747ec77da71bf1a` |
| `nf_core/modules/nf-core/samtools/index/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/samtools/index/main.nf` | `5b580a50975391e9` |
| `nf_core/modules/nf-core/samtools/stats/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/samtools/stats/main.nf` | `8976b5974bca2471` |
| `nf_core/modules/nf-core/samtools/flagstat/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/samtools/flagstat/main.nf` | `7461597e24e3bdc7` |
| `nf_core/modules/nf-core/samtools/idxstats/main.nf` | `nf-core/modules` | `4cb805963c` | `modules/nf-core/samtools/idxstats/main.nf` | `c8fe929bdeca5dfc` |
| `nf_core/subworkflows/nf-core/bam_stats_samtools/main.nf` | `nf-core/modules` | `4cb805963c` | `subworkflows/nf-core/bam_stats_samtools/main.nf` | `92cb579d936838ee` |
| `nf_core/subworkflows/nf-core/bam_sort_stats_samtools/main.nf` | `nf-core/modules` | `4cb805963c` | `subworkflows/nf-core/bam_sort_stats_samtools/main.nf` | `23f89098597a1d0f` |
