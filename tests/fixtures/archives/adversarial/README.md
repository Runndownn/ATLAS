# Versioned adversarial archive corpus

This directory contains the policy manifest for the bounded synthetic archive
corpus used by the structural-inspection and derivation-lineage tests. The
test creates the byte containers in a temporary directory from the manifest;
no executable, networked, or destructive payload is stored here.

Each case declares the expected policy result and the maximum resource budget
under which it must finish. Keeping the provenance in version control makes a
future corpus expansion reviewable without making generated binary fixtures an
authority.
