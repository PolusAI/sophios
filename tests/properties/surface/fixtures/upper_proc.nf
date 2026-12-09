nextflow.enable.dsl = 2

process UPPER {
  input:
  val msg

  output:
  stdout emit: out

  script:
  """
  printf '%s' "${msg}"
  """
}
