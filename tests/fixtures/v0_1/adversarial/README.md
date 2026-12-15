# ATLAS adversarial characterization fixtures v0.1

These are inert fixture declarations. Tests generate the actual ZIP/TAR bytes
inside a per-test temporary root so no archive, link, device node, executable,
credential, or operator path is stored in the repository.

The declarations cover traversal, absolute names, links, device entries,
nested depth, compression ratio, declared/actual-size investigation, partial
extraction, source mutation, symlink capability, analyzer output shapes, event
store failure, same-process control, and second-process control.

Every generated fixture is bounded by the limits in `manifest.json`. A
capability-limited case is an explicit investigation record, not an implicit
skip.
