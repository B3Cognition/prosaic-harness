# Harness 0.9.23

The wheel includes the [conversation guide](conversations.md), release notes,
and [runnable examples](../examples/README.md). Run
`python -m pip show --files b3-prosaic-harness` to locate them. The source
distribution includes the test sources and fixtures.

Set `schema_feedback: declared_paths` on an agent step to show schema-declared
property names in retry feedback. The default uses opaque paths. Dynamic keys
also stay opaque. See [schema feedback paths](schema-feedback.md) for the
rules and native workflow API.

Use `prosaic_harness.testing.stable_fingerprint()` for snapshots of workflows
that use ephemeral loopback ports in tests. Production workflow seals continue
to bind the actual port. See [snapshot-testing fingerprints](workflow-factory.md#snapshot-testing-fingerprints).

This release retains the Runtime 0.9.25 dependency floor and the separately
versioned PostgreSQL store 0.4.6.
