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

The model receives the whole request: prompt, reply schema, tool message and tool
definitions. Judge the change on that. Before it goes to a live test, compare the full
renders of both commits with `scripts/compare_prompt_renders.py`.
