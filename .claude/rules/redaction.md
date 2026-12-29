---
paths:
  - "faultmaven/infrastructure/security/**"
  - "faultmaven/core/investigation/prompts/context_builder/**"
  - "faultmaven/core/investigation/milestone_engine/generation.py"
  - "faultmaven/modules/agent/tools/**"
  - "faultmaven/modules/case/api/title_generation.py"
  - "faultmaven/modules/preprocessing/extractors/config_extractor.py"
  - "faultmaven/modules/knowledge/domain/services/preparation.py"
  - "tests/eval/redaction_acceptance/**"
  - "tests/unit/infrastructure/security/**"
---

# Redaction

The design is settled: `docs/architecture/security/case-scoped-pii-redaction.md`. A case's text is stored
and its prompts are assembled raw; the engine redacts them where they leave for a model. The other readers (titles,
configs, documents) are described there.

Before filing or fixing a secret that is not hidden, read "When a new gap is found" there. It says where known misses
are listed (the named limits, #3489), when one is fixed (real use shows it), where the fix goes, and which approaches
were tried and dropped.
