# ATLAS characterization baseline and correction gate

The characterization suite is a precondition for P0 ATLAS corrections. It
records current behavior before hardening or refactoring changes it. Current
expectations are evidence, not production readiness claims.

## Local gate

From the repository root:

```text
python -m tests.characterization.ci_gate --output test-artifacts/characterization-report.json
python -m pytest -q tests/characterization --junitxml=test-artifacts/characterization-junit.xml
python -m compileall -q tests/characterization
ruff check tests/characterization
```

`tests/fixtures/characterization-baseline.json` is the public gate input for the
suite. It pins required test modules, adversarial case coverage, resource
bounds, source hashes, validation commands, and the contract required to
change a target expectation. A changed current expectation without linked
implementation and reviewer evidence is a gate failure.

## Fixture lifecycle

Fixtures are versioned declarations under `tests/fixtures/v0_1/`. Tests create
actual hostile archives and mutation targets only inside per-test temporary
roots. The fixture helpers refuse absolute or escaping paths, require an owned
cleanup marker, cap bytes/files/rows/text, redact secret-like content, and never
perform network probes. Capability-limited cases are declared in the manifest
with a retained reason; they are not hidden pytest skips.

## Failure evidence and CI policy

The CI job always retains the bounded JUnit and JSON capability/baseline report
when the characterization job fails. Artifact upload failure cannot turn the
test result green. CI permissions are read-only for repository contents. The
public test/API evidence capture remains normalized for timestamps, UUIDs,
temporary roots, paths, event rows, and filesystem effects.

The CLI/API state suite performs three-run evidence-hash comparison for each
selected scenario. The adversarial suite adds controlled barriers, bounded
subprocess control, archive safety, source mutation, analyzer-shape, and fault
cases. Corrections must update only the target expectation that the linked
implementation task changes and must refresh this baseline through review.
