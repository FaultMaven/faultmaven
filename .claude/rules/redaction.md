---
paths:
  - "faultmaven/infrastructure/security/**"
  - "faultmaven/core/investigation/prompts/context_builder/**"
  - "tests/eval/redaction_acceptance/**"
  - "tests/unit/infrastructure/security/**"
---

# Redaction

The design is settled: `docs/architecture/security/case-scoped-pii-redaction.md`. Text is stored and assembled raw,
and redacted once, where it leaves for a model.

Before filing or fixing a secret that is not hidden, read "When a new gap is found" there. It says where known misses
are listed (the named limits, #3489), when one is fixed (real use shows it), where the fix goes, and which approaches
were tried and dropped.
