"""Per-run reliability of the two engine↔model contracts.

Separate from ``tool_loop_metrics`` (context budget) and ``lifecycle_metrics``
(INV-XX invariants) for the same reason those are separate from each other:
different question. The question here is **how reliably does the configured
model hold up its side of the two structured contracts the investigation
engine depends on** — invoking tools well-formedly, and returning a response
the schema accepts. These are the reliability metrics a model A/B evaluation
reads (tool-call success rate, schema-validity rate); they are read-only and
never change what the engine does.

No provider/model labels on purpose: an evaluation run configures ONE
(provider, model) per role for the run's lifetime, so attribution comes from
run isolation (scrape before/after), and per-model labels would need
provider/model plumbed through the engine for no additional information.

Read as rates, never the numerator alone:

- ``faultmaven_tool_call_attempts_total``: every investigation-tool invocation
  the model emitted, by ``tool`` and ``outcome``. The *well-formed invocation
  rate* — the A/B "tool-call success" metric — is
  ``(ok + execution_error) / total``: an ``execution_error`` is a well-formed
  call whose TOOL failed (infrastructure noise, not model behavior), while
  ``invalid_args`` (arguments that don't parse as JSON) and ``unknown_tool``
  (a name the call did not offer, hallucinated or withheld — refused at
  dispatch since #1964, and bounded to ``unknown`` label the same way
  ``tool_loop_metrics`` bounds it) are the model failing the contract.
  The schema tool is deliberately NOT counted here — it is the response
  channel, measured by the schema counter below.

- ``faultmaven_schema_validation_total``: every structured response body the
  engine validated, by ``schema`` and ``outcome``, one increment per body.
  Every body goes through the degradation ladder
  (``_validate_with_degradation``), which is the one place that counts: it is
  reached from the tool-augmented path's schema-tool call, from
  ``_parse_text_as_schema``, and from the non-tool structured single-shot path
  (what a tool-incapable model, the ``ToolCallingUnsupportedError`` fallback, a
  FUNCTION_CALLING single shot and fm#1116's tool-less turn all run). That last
  path used to validate directly with ``model_validate_json`` and count
  separately; it has shared the ladder since fm#1116.

  Outcomes: ``clean`` (validated as emitted), ``repaired`` (validated first
  try, but only after an out-of-range confidence was rescaled from a percentage
  or a ``bool`` coerced — the model's meaning kept, nothing discarded; fm#1502),
  ``pruned`` (part of the body was discarded to keep the rest: an invalid list
  entry or optional sub-object quarantined, or a state field reset to its
  default, or an out-of-range confidence removed — dropped from an
  update-shaped record, or set aside for ingest to decide on a link — or an
  off-enum ``MilestoneUpdates.accepted_fix_reported_in``,
  ``mitigation_disposition`` or ``relief`` dropped, #2427, #2100, #3332),
  ``state_dropped`` (state_updates unrecoverable, conversational fallback),
  ``response_synthesized`` (required agent_response missing, placeholder
  filled, state_updates KEPT),
  ``response_synthesized_state_dropped`` (the placeholder validated only after
  dropping every state update as well), ``failed`` (unrecoverable, re-raised).

  ``repaired`` is its own outcome rather than ``clean`` because a repair
  happens INSIDE Pydantic: the ladder sees a first-try success, and folding it
  into ``clean`` would report a body whose confidences were all rewritten as
  one the model got right. ``repaired`` applies only when nothing was pruned
  or dropped; a body that needed both a repair and a prune is ``pruned``.

  The A/B "schema-validity" metric is ``clean / total``. Read state loss,
  approximately, as ``(state_dropped + response_synthesized_state_dropped +
  faultmaven_schema_state_updates_repairs_total{repair=~"string_dropped|non_object_dropped"}) /
  total`` — the last term is state dropped BEFORE validation, in a body that
  can then still validate ``clean`` (fm#1753), so no outcome here shows it.
  It is approximate both ways: a filler ``string_dropped`` string (``"none"``)
  carried no update, and a missing or ``null`` value in a cut tool-input
  response, which can have lost state, is counted ``absent_defaulted`` (#2811);
  a ``PARTIAL`` object that lost its rest is counted ``json_recovered`` (#3249). An
  undecodable leaked value is not in that term (fm#1823): a leaked parameter
  whose VALUE its field neither takes as text nor can decode is still
  recovered, counted ``xml_recovered``, and the ladder resets that one field,
  so the body is counted ``pruned`` and the state fields lifted beside it are
  kept. Such a body counted ``string_dropped`` before fm#1823, with every
  sibling lost. The synthesized-and-dropped rung is deliberately NOT folded
  into ``response_synthesized``: it loses everything that rung loses AND the turn's
  state, and counting the worse disposition as the lesser one is how a
  state-loss rate under-reports. The outcomes are not claimed to form a total
  order of severity; each names a specific loss, and a consumer sums the ones
  it cares about.

- ``faultmaven_schema_field_repairs_total``: every out-of-range confidence the
  engine acted on, and every off-enum ``MilestoneUpdates.accepted_fix_reported_in``
  (#2427), ``mitigation_disposition`` (#2100) or ``relief`` (#3332) it dropped, by ``schema`` (the model class owning the field, e.g.
  ``HypothesisToAdd``), ``field`` and ``action`` — ``rescaled`` (a value in
  ``(1, 100]`` read as a percentage), ``coerced`` (a ``bool``), ``dropped``
  (removed from an update-shaped record, the stored value kept; for
  ``accepted_fix_reported_in``, the value is dropped and the fix is dated to
  the registration turn) or ``pruned`` (the record carrying it removed).
  Field-level where the outcome above is body-level, so a repair and a drop
  are counted separately (fm#1502). Link
  confidences are counted at INGEST, the only point that knows whether the link
  is new; a body that never reaches ingest (a retried or failed generation)
  contributes nothing for them. One schema outside the engine is counted here
  too: document triage's ``TriageResult.confidence`` (the classifier role,
  fm#1672), whose unrepairable values are ``defaulted`` — treated as absent,
  so the default's advisory path applies rather than the hard reject.

- ``faultmaven_schema_state_updates_repairs_total``: every ``state_updates``
  the engine settled before validation, by ``schema`` and ``repair`` —
  ``xml_recovered`` (the model's leaked single-parameter form,
  ``<parameter name="K">VALUE`` with no closer, recovered into the object, with
  any state field that leaked to the top level lifted back in),
  ``json_recovered`` (a JSON object holding an applied state field, with the
  response's fields leaked after it, recovered with each lifted back where the
  arguments lack it and its field takes it; a lost rest marks PARTIAL, #3249),
  ``non_object_dropped`` (a non-empty list, coerced to ``{}``: state LOST, and
  the turn no longer fails validation),
  ``string_dropped`` (any other non-blank string, or any string in a response
  the provider reported cut at ``max_tokens``, a blank one included, coerced to
  ``{}``: the turn's state updates are LOST, yet the body validates ``clean``
  because ``{}`` takes the defaults) or ``absent_defaulted`` (a value that
  could not have carried a state field — missing, null, a blank string in a
  response that was not cut, ``[]``, a number or a bool — defaulted, nothing
  lost). A dict is not counted.
  ``xml_recovered`` and ``json_recovered`` count a recovery, not a validated
  body: the recovered body is validated afterwards and counted on
  ``faultmaven_schema_validation_total`` like any other (fm#1753).
"""

from faultmaven.infrastructure.shims.metrics import OTHER, Counter

#: Every tool ``_create_investigation_tools`` can register, and ``unknown`` for a
#: name the call did not offer. A tuple because core may not import the agent
#: module; ``test_metric_vocabularies_2749.py`` ties it to the tool classes.
TOOL_NAMES = (
    "case_evidence_search",
    "deep_analysis",
    "find_entity",
    "kb_qa",
    "list_top_entities",
    "reclassify_evidence",
    "search_file",
    "vectorize_file",
    "web_search",
    "unknown",
)

#: The engine's structured responses. A tuple because ``schemas`` imports this
#: module through ``confidence_repair``; tied to them by the same test.
RESPONSE_SCHEMAS = (
    "InquiryResponse",
    "InvestigationResponse_Diagnosis",
    "InvestigationResponse_General",
    "InvestigationResponse_Mitigation",
    "InvestigationResponse_Treatment",
    "TerminalResponse",
)


def response_schema_label(name: str) -> str:
    """*name* when it is an engine response schema, else ``other``."""
    return name if name in RESPONSE_SCHEMAS else OTHER


# Pinned by tests for the same reason as SCHEMA_VALIDATION_OUTCOMES below.
# ``execution_error`` covers both a tool that returned success=False and a
# tool whose dispatch RAISED — the attempt is recorded either way, so the
# denominator does not shrink on the worst turns.
TOOL_CALL_OUTCOMES = ("ok", "execution_error", "invalid_args", "unknown_tool")

tool_call_attempts_total = Counter(
    "faultmaven_tool_call_attempts_total",
    "Investigation-tool invocations emitted by the model in the DA tool loop, "
    "labeled by ``tool`` and ``outcome`` (ok | execution_error | invalid_args "
    "| unknown_tool). Well-formed-invocation rate = (ok + execution_error) / "
    "total.",
    ["tool", "outcome"],
    label_values={"tool": TOOL_NAMES, "outcome": TOOL_CALL_OUTCOMES},
)

# The label vocabulary, pinned by tests: a call site that spells an outcome
# not in this tuple mints a new label silently, and the rates above are then
# computed over a population that quietly changed shape.
SCHEMA_VALIDATION_OUTCOMES = (
    "clean",
    "repaired",
    "pruned",
    "state_dropped",
    "response_synthesized",
    "response_synthesized_state_dropped",
    "failed",
)

schema_validation_total = Counter(
    "faultmaven_schema_validation_total",
    "Structured response bodies the engine validated (every body goes through "
    "the degradation ladder), labeled by ``schema`` and final ``outcome`` "
    "(clean | repaired | pruned | state_dropped | response_synthesized | "
    "response_synthesized_state_dropped | failed). Schema-validity rate = "
    "clean / total; state-loss rate, approximately = (state_dropped + "
    "response_synthesized_state_dropped + "
    "faultmaven_schema_state_updates_repairs_total{repair=~"
    '"string_dropped|non_object_dropped"}) / total: state dropped before '
    "validation still validates clean (a filler string_dropped lost nothing; "
    "a value lost to a cut can be absent_defaulted).",
    ["schema", "outcome"],
    label_values={"schema": RESPONSE_SCHEMAS, "outcome": SCHEMA_VALIDATION_OUTCOMES},
)

# Pinned by tests, for the same reason as the tuple above.
SCHEMA_FIELD_REPAIR_ACTIONS = ("rescaled", "coerced", "dropped", "pruned", "defaulted")

#: The nested models whose validators report a repair, and the fields they
#: report; tied to ``schemas`` and the document triage by the same test.
REPAIRED_SCHEMAS = (
    "EvidenceConclusion", "EvidenceToAdd", "HypothesisEvidenceLinkToAdd",
    "HypothesisToAdd", "HypothesisUpdate", "MilestoneUpdates",
    "NodeEvidenceLinkToAdd", "RootCauseConclusionUpdate", "TriageResult",
    "WorkingConclusionUpdate",
)  # fmt: skip
REPAIRED_FIELDS = (
    "accepted_fix_reported_in", "confidence", "likelihood",
    "mitigation_disposition", "relief", "root_cause_likelihood",
    "stance_confidence",
)  # fmt: skip

schema_field_repairs_total = Counter(
    "faultmaven_schema_field_repairs_total",
    "Out-of-range confidence values the engine acted on, and off-enum "
    "MilestoneUpdates.accepted_fix_reported_in, mitigation_disposition and relief "
    "values it dropped, labeled by "
    "``schema`` (owning model class), ``field`` and ``action`` (rescaled | "
    "coerced | dropped | pruned | defaulted). Link confidences are counted at "
    "ingest.",
    ["schema", "field", "action"],
    label_values={
        "schema": REPAIRED_SCHEMAS,
        "field": REPAIRED_FIELDS,
        "action": SCHEMA_FIELD_REPAIR_ACTIONS,
    },
    sparse="a per-body series, so a first event lost to one born at 1 is noise",
)

# Pinned by tests, for the same reason as SCHEMA_VALIDATION_OUTCOMES.
STATE_UPDATES_REPAIRS = (
    "xml_recovered",
    "json_recovered",
    "string_dropped",
    "non_object_dropped",
    "absent_defaulted",
)

schema_state_updates_repairs_total = Counter(
    "faultmaven_schema_state_updates_repairs_total",
    "state_updates settled before validation, labeled by ``schema`` and "
    "``repair`` (xml_recovered | json_recovered | string_dropped | "
    "non_object_dropped | absent_defaulted). string_dropped and "
    "non_object_dropped are lost state: the body still validates clean.",
    ["schema", "repair"],
    label_values={"schema": RESPONSE_SCHEMAS, "repair": STATE_UPDATES_REPAIRS},
)
