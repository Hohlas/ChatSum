---
name: Code
description: Engineering rules for writing or changing code: tests and doubles, dependencies, layering, errors, secrets, CI. Load before editing code.
---

# Code rules

- Start with tests; use the project's standard runner.
- Make test doubles no more permissive than the real object: a call the real object would reject must fail the test.
- Pin exact dependencies with a lock file; do not leave floating ranges in the working project.
- Split code by responsibility, not by line count; one module, one reason to change.
- Keep no mutable global state: pass configuration and dependencies explicitly.
- One change, one kind: never mix refactoring, a bugfix and a feature.
- Separate logic from I/O: decisions in pure functions, network and files at the edges.
- Handle errors and retries deliberately at every external call; never swallow exceptions.
- Make operations idempotent: a repeated run must not duplicate the result.
- Keep secrets out of the repository and log only a mask.
- Keep a single source of truth for configuration and documentation; delete what is stale.
- Enforce every checkable rule as an automated check in CI; a red CI blocks a change.
