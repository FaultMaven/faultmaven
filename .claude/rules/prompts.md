---
paths:
  - "faultmaven/core/investigation/prompts/**"
---

# Prompt text

The rules for this text are stated once: "Rules for the text" in
`docs/architecture/investigation-engine/prompt-token-budget-allocation.md` §2.1.

Before you change a sentence, ask:

- Is it true in the code, in every variant that renders it?
- Does anything else the model is sent pull the other way?
- Is it said twice, or no longer needed?

To see what a change does to every variant, run `scripts/compare_prompt_renders.py`.
