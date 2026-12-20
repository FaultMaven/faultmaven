# Wiring issues and the tests that pin them

A wiring issue is about where redaction is called, not what it finds, so no
acceptance row scores it from text: `consumers.score` returns `None` for a
`wiring` or `process` row and names the row's `existing_test`. This file covers
the redaction wiring issues that have no row of their own. Each entry gives the
issue as closed and the tests on this tree that pin its fix. Test paths are
relative to the repository root.

| Issue | Fix as closed | Pinned by |
|---|---|---|
| #1702 | One home for "should this prompt be redacted": `should_redact` / `model_boundary_redaction` in `infrastructure/security/case_redaction.py` (#1913). The second copy's module, `suggestion_service.py`, was deleted (#1918). | `tests/unit/infrastructure/security/test_model_boundary_redaction.py::test_should_redact_is_defined_once`, `::test_should_redact_truth_table`, `::test_every_redaction_context_is_enabled_by_should_redact`. The issue's other half, the evidence-recency key, lost its duplicate when `suggestion_service.py` was deleted. **No test pins one home for it** (`_evidence_recency_key`, `core/investigation/prompts/context_builder/evidence.py`). |
| #1735 | Settled as a documentation fix (#1739): PII redaction happens at the LLM boundary only, and preprocessing stores the structural index raw. A config upload is the one later exception: #3179 redacts it on the routes that store it. | Raw storage for a non-declaring extractor: `tests/unit/modules/preprocessing/test_fallback_redaction_3179.py::TestANonDeclaringExtractorIsUnchanged::test_every_route_matches_main`. Redaction at the boundary: `tests/unit/infrastructure/security/test_model_boundary_redaction.py`. **No test pins** that `classify_and_extract` takes no redaction context. |
| #1901 | The case-to-runbook conversion's model call gets its own model-boundary redaction, decided as the investigation path decides it. | `tests/unit/modules/knowledge/test_conversion_model_boundary_redaction_1901.py`: `TestTheCasePath::test_it_redacts_exactly_when_the_investigation_path_does`, `TestTheCasePath::test_the_truncation_retry_resends_the_redacted_text`, `TestTheDocumentPath::test_each_call_redacts_exactly_when_the_investigation_path_does`. |
| #1949 | A prompt rebuilt after the case pass (tool-calling fallback, context-overflow retry) is redacted again. | `tests/unit/core/investigation/test_rebuilt_prompts_are_redacted_1949.py`: `TestTheToolCallingFallbackPromptIsRedacted::test_the_rebuilt_prompt_the_non_tool_path_sends_is_redacted`, `TestTheContextOverflowRetryPromptIsRedacted::test_the_minimal_retry_prompt_is_redacted`, `TestToolResultsAreRedactedBeforeTheModelSeesThem::test_a_tool_result_goes_back_redacted`. |
| #1956 | Sub-agent and side calls in a turn (case evidence search, kb_qa, deep analysis, intent classifier, auto-title) share the turn's case redaction context. A placeholder anywhere is not a title. | `tests/unit/modules/agent/test_turn_calls_share_one_redaction_context_1956.py`: `TestCaseEvidenceSearchSendsRedactedChunks`, `TestKBQASendsRedactedSynthesis`, `TestDeepAnalysisSendsRedactedSections`, `TestTheIntentClassifierSendsTheRedactedMessage`, `TestTheTitle::test_the_title_prompt_is_case_redacted`, `TestOneContextPerTurn`. Registry merge: `tests/unit/infrastructure/security/test_case_redaction_one_context_1956.py`. The AST send-site guard the issue mentions (`tests/unit/architecture/test_llm_send_sites_are_case_redacted_1956.py`) is no longer on this tree: #1998 replaced it. |
| #1957 | The `external` deep-analysis backend, which uploaded raw evidence, was retired (#1962). `DEEP_ANALYSIS_BACKEND` admits `local` or `disabled` only. | `tests/unit/config/test_deep_analysis_backend_setting.py::test_a_retired_backend_fails_the_whole_settings_load`, `::test_any_other_value_fails_at_settings_load`, `::test_local_builds_the_service_on_the_router`. |
| #1971 | Superseded by #1998 (#2023, #2034, #2035): the AST data-flow guard was retired and replaced by type-level enforcement at the model dispatch. | The #1998 tests below. **No test is specific to #1971**: its evasion shapes are not reachable under the type check, and no test was kept for them. |
| #1981 | A runbook title is scrubbed on create as it is on update, on every create path. | `tests/unit/modules/knowledge/test_item_title_scrubbed_on_create_1981.py`: `TestIngestRunbook::test_the_stored_row_and_the_vectors_carry_the_scrubbed_title`, `TestIngestRunbook::test_a_title_that_cannot_be_scrubbed_is_not_written`, `TestUploadDocument::test_every_row_and_the_response_carry_one_scrubbed_title`. Writer census: `tests/unit/modules/knowledge/test_knowledge_item_writers_are_pinned_1981.py`. |
| #1998 | Model-bound content is a minted `ModelText`. A raw send is refused at the one dispatch seam, `route_model_call`, and at router entry. | `tests/unit/infrastructure/llm/test_route_model_call_1998.py::test_a_raw_send_is_refused_at_the_seam`, `tests/unit/infrastructure/llm/test_router_remints_1998.py::test_a_dropped_raw_prompt_is_refused_at_entry`, `tests/unit/infrastructure/security/test_model_text_1998.py`, `tests/unit/architecture/test_model_text_mint_lexical_1998.py::test_a_planted_violation_is_caught`, `tests/unit/architecture/test_model_refusal_propagates_1998.py::test_a_refusal_reaches_the_boundary`, `tests/unit/architecture/test_non_case_text_census_1998.py`. |
| #2235 | One `DataSanitizer` per composition, injected into the router. Presidio is probed once per URL. | `tests/integration/container/test_one_sanitizer_per_composition_2235.py::test_a_composition_builds_one_sanitizer_and_the_router_holds_it`, `::test_with_service_checks_on_presidio_is_probed_once_per_url`; `tests/unit/infrastructure/llm/test_router_sanitizer_injection_2235.py::test_an_injected_sanitizer_is_the_one_the_router_redacts_with`, `::test_a_patched_sanitizer_is_restored_and_a_deleted_one_fails_closed`. |
| #2524 | Not built as written (2026-11-08 ruling on #2516). The redaction registry is written outside the turn's commit by design: the extra entries are a harmless superset. The statement of which writes sit outside the commit moved to the store registry (#2616). | **No test pins it.** A redaction-registry entry written by a turn that later fails is unpinned either way. The ruling makes this intended, so there is no fix to pin. |

## Wiring rows with no covering test

These rows in `rows/issue.jsonl` and `rows/review.jsonl` have an empty
`existing_test`:

- `1340-4` (C7): a known secret logged through a real log call, both a
  structlog-native record and a foreign stdlib record, is absent from the
  emitted record, and the processor never drops the line on error.
- `3293-43` (C6): one pattern-stated token prefix is read in every slot, and
  `_URL_TOKEN_PREFIX_RE` is retired.
- `pr3499-r1-5-1` (C5, `process`): `read_units` charges the three readings.
  The owner ruled this needs no change.
