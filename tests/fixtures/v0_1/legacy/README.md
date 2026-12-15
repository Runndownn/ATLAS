# ATLAS v0.1 migration fixtures

These files preserve the two unversioned examples that existed before
`PipelineDefinitionV1` became canonical. They are test inputs only; shipped
examples remain v1. The document-processing fixture is expected to fail
migration because it requests controlled extraction while omitting the
canonical structural-discovery predecessor.
