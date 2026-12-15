# ATLAS state-sequence regression fixtures

This directory contains small synthetic, secret-free transition sequences
retained after model-based lifecycle verification. Fixtures are replayed by
`tests/state_machine/test_transition_sequences.py` after the deterministic
job/phase bootstrap. They contain only bounded command-generation actions;
the test derives fencing tokens and evidence references from the local model.

The manifest is the authority for the schema, step bound, provenance, and
fixture hashes. A fixture is a regression input, not proof by itself: the
replay test must compare every step against the reference model and durable
SQLite projection.
