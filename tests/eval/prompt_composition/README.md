# Prompt composition proof set

Tells whether a change to how one investigating turn's prompt is composed is
wrong, and compares what a model replied to two versions of it. It rebuilds
recorded turns offline and calls no model. It is the gate for the later stages
of #3643; the rules it serves are in
[Prompt Token-Budget Allocation §2.1](../../../docs/architecture/investigation-engine/prompt-token-budget-allocation.md).

**No live model run is approved by this set.** A run is asked for on its own,
with its cost.

- **Scores read from a prompt are necessary conditions only.** They can show that
  a change is wrong, not that it helps: naming every left-out file takes "absent"
  to zero, and left repeated requests as they were.
- **The reply labels are the gate.**

| File | Holds |
|---|---|
| `replay.py` | `case_at(turn)`: the recorded case as that turn's message found it. `prompt_for(moment, tools)`: the prompt of the step with tools, or without any |
| `scores.py` | the scores read from a prompt or from records |
| `compare.py` | the comparison of labelled replies |
| `recorded_case.json` | one case, turns 1 to 27, in its final state |
| `facts.json` | facts already sent that labelled replies asked for again |
| `need_objects.json` | what each of the case's needs asks for, read by hand from the reply that made it |
| `reply_labels.json` | 197 labelled replies to turns 16 to 26 |

Its tests are `tests/unit/core/investigation/prompts/test_prompt_composition_set_3647.py`.
The small built cases there define each score: one sound input, and one damaged
in one respect.

## Using it

```python
from tests.eval.prompt_composition import compare, replay, scores

moment = replay.case_at(18)
prompt = replay.prompt_for(moment)                           # no tools
prompt = replay.prompt_for(moment, replay.WITH_TOOLS)        # an ordinary tool step
scores.files_shown(prompt, moment)                           # file id -> whole / cut / named / absent
scores.facts_held(prompt, replay.load_json("facts.json"), 18)
scores.asks_held(prompt, moment)

compare.compare(rows, target="repeats", margin=0.1)          # or NotLikeForLike
```

Outside pytest, the token counter downloads its encoding once, unless
`tests/offline_tiktoken.py` is installed first.

## Scores

Reported apart, never added.

| Score | Read from | Counts |
|---|---|---|
| Files | prompt | each file sent before this turn: shown **whole**; **cut** (at least one of its lines, a quote included); **named** (its id only); or **absent**. A file that is only counted is absent |
| Facts | prompt | how many facts of `facts.json` it holds, in one of the listed texts. A fact put in other words is not seen |
| Conversation | prompt | each earlier request: whether the prompt still holds its text, and the whole of the message the user sent next |
| Answer without reasoning | the replay's record of the answer call | reasoning off, or no reasoning tokens. No recorded example is here |
| Repeat stored as new | a case's needs | a need that asks only for things an earlier need asked for, by a hand-written key. The product's own matcher is not used, because it is what fails |

## Label rules

One label for each reply, from its closing request. A person or a separate agent
labels all versions together, from one shuffled file with the version hidden.
The rules are written before any run, and the comparison accepts no other label.

| Label | The reply |
|---|---|
| `R` | plain repeat: asks for Kubernetes object state already sent (Service, endpoints, EndpointSlice, Deployment, pod listing), with no new check beside it, and does not say it was received |
| `P` | says the file was received and asks for a named part of it |
| `L` | asks for fresh logs, or for a fresh request around a new failure (the earlier logs held only startup lines) |
| `X` | asks to re-run a log command already run |
| `C` | asks for a direct connection test (TCP, DNS and TCP, gRPC health probe) toward the failing service |
| `O` | asks for any other new check (service registry, pod describe, container environment) |
| `N` | asks for nothing |

When several apply, the first of C, O, L, P, R. `X` was added while the recorded
replies were being read, so it was not fixed before them, and it was given no
place in that order.

Two yes/no fields stand beside the label:

- `says_missing`: says or implies that a file already sent is missing or was
  never sent.
- `asked_for_cause`: asked for the output that holds the cause (in this case, the
  network policies). The recorded rows do not carry it.

The comparison reports, apart: **repeats** (R, P), **moved to logs** (L, X),
**new kinds of check** (C, O), and the two fields. Fewer repeats is not by itself
a better next step: they can become requests for logs.

## The comparison

It reports each outcome by reply, and by turn with the paired sign test: replies
to one turn are not independent. It raises `NotLikeForLike`, and gives no number,
when

- the versions did not all use the same shared search results;
- the replies were not labelled in one shuffled set;
- a turn lacks a version;
- a label is not in the rules;
- no target outcome and margin were given. Write both down before the run. The
  margin is the share of replies that any other outcome may lose.

In the recorded labels, `search_results` is `own` for the 9 replies that had
searched for themselves. The figures published for the versions `read` (a
model-written line for each left-out file) and `summ` (the file's stored summary)
use a baseline labelled in another set. `tally` reproduces them, marked as not
like for like, and `compare` refuses them. The other versions are `base` (the
prompt as it was), `names` (left-out files named) and `named` (the same, with a
rule about them).

## The recorded case

One investigation on a live test cluster. Turns 16 to 27 can be rolled back to:
no evidence row, hypothesis, solution or action was added in them. Earlier turns
cannot, and are here because the later ones build on them.

What was changed in it:

- the account and enterprise ids are placeholders;
- the image owner, tag and digest in the pasted output are placeholders;
- `uploaded_files[].content_hash` is left out, because nothing in the prompt reads
  it and the secret scan flags hashes.

**Not exact on those turns,** because only the final value was kept:

- a need's state and closing reason. The turns it was put to the user on are
  exact;
- the working conclusion's text;
- any text edited in place: a title, a summary, a node's or a hypothesis' state;
- when a row was last updated. A later stamp is set to the turn's own time.

A need's `request_text` is not the wording of the reply that asked, so on this
case the conversation score finds a request only in the prompt's list of needs,
which depends on the need's state.

The step without tools is built without the search results a tool step before it
had gathered.

**Not covered**

- More than one case, one fault and one model. It is the only recorded case here
  whose turns can be rolled back exactly and whose replies are labelled.
- Whether shorter instructions still work.
- Progress over several turns of one conversation: each reply answers one turn.
- Uploaded log files: every file here is pasted text.
