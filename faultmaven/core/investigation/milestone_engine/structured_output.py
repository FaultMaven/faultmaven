"""Parsing and repairing the LLM's structured (schema-tool-call) response: schema validation, degradation, sub-record pruning and the text/JSON fallback parsers."""

import difflib
import json
import logging
import re
import types
import typing
from typing import Any, Optional

from pydantic import BaseModel, TypeAdapter, ValidationError

from faultmaven.core.investigation.confidence_repair import (
    CONFIDENCE_REPAIRS_CONTEXT_KEY,
    CONFIDENCE_UNREPAIRABLE,
    MEANING_PRESERVING_ACTIONS,
    ConfidenceAction,
    ConfidenceRepair,
)
from faultmaven.core.investigation.confidence_repair import (
    count as count_confidence_repair,
)
from faultmaven.core.investigation.reliability_metrics import (
    response_schema_label,
    schema_state_updates_repairs_total,
    schema_validation_total,
)
from faultmaven.core.investigation.schemas import (
    BaseInteractionResponse,
    StateDrop,
)
from faultmaven.infrastructure.llm.json_response import (
    loads_llm_json,
)
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.utils.serialization import depth_exceeds

from .response_synthesis import (
    synthesized_agent_response,
)

logger = logging.getLogger(__name__)


def _parse_schema_tool_call(
    tool_call: Any,
    schema_model: Any,
    *,
    cut: bool = False,
) -> BaseInteractionResponse:
    """Parse a schema tool call response into a Pydantic model.

    Applies the same JSON cleanup (nested parsing + enum fixing) as the
    single-shot path in _generate_structured_output. *cut* says the provider
    reported the response stopped at ``max_tokens``; a cut ``state_updates``
    string is never recovered (:func:`_normalize_state_updates`).
    """
    args = tool_call.function.get("arguments", "{}")
    if isinstance(args, dict):
        content = json.dumps(args)
    else:
        content = args

    # Parse JSON (strict=False allows control chars in LLM-generated strings)
    content_obj = json.loads(content, strict=False)

    # Recursively parse nested JSON strings
    content_obj = _parse_nested_json(content_obj, schema_model)

    # Recover the leaked parameter form, or coerce unresolvable state_updates
    # to {} so Pydantic field defaults apply (counted either way).
    # Tool input the provider built can be partial and still parse.
    content_obj, pre_drop = _normalize_state_updates(
        content_obj, schema_model, cut=cut, cut_may_truncate=cut
    )

    # Fix hallucinated enum values
    schema_dict = schema_model.model_json_schema()
    content_obj = _fix_enum_violations(
        content_obj,
        schema_dict,
        root_defs=schema_dict.get("$defs"),
    )

    # Validate with Pydantic, degrading gracefully instead of 500ing on a
    # single malformed sub-record (parse-time cross-field validators).
    parsed = _validate_with_degradation(content_obj, schema_model, pre_drop=pre_drop)

    # Dropped-field detection: compare what the LLM emitted to what the
    # schema accepted. Any key the LLM put in the dict that isn't a
    # field on the schema gets silently dropped by Pydantic's default
    # extra="ignore". Log it so prompt-schema drift becomes observable.
    # Motivated by the prompt-instructs/schema-rejects bug class found
    # via behavioral eval — see ADR / docs.
    _log_dropped_fields(content_obj, parsed, schema_model)
    return parsed


def _record_schema_validation(schema_model, outcome: str) -> None:
    """One increment on ``schema_validation_total``.

    Shared by the degradation ladder and the non-tool structured
    single-shot path so both dispositions land in the same population —
    the A/B schema-validity rate is only meaningful over a denominator
    that includes every body the engine validated.
    """
    schema_validation_total.labels(
        schema=response_schema_label(schema_model.__name__), outcome=outcome
    ).inc()


def _synthesize_agent_response(parsed: Any, stop_reason: StopReason) -> Any:
    """Name an unusable ``agent_response`` by the response's stop reason.

    The engine owns response synthesis because it is the only layer that
    can see WHY the answer is unusable (#1442). Applied at the two places
    a parsed structured response leaves the LLM call with its envelope
    still in hand — the single-shot structured path and the tool loop's
    schema-tool call — rather than inside ``_validate_with_degradation``,
    which is shared with ``_parse_text_as_schema``: that recovery path
    must see the model's own blank answer to reject a prose-embedded
    example block, and a placeholder written first would pass its check.
    Moving synthesis up keeps the validator purely structural and passes
    nothing new down to it.

    Takes the stop reason rather than the response so the CALLER decides
    what it means: both callers pass :func:`schema_answer_stop_reason`,
    because at both a tool call is the answer rather than a handoff.

    Fires only when the answer is blank (missing answers were blanked by
    the validator). The result is a copy carrying
    ``_agent_response_synthesized``; *parsed* is returned unchanged when
    the answer is usable or the stop reason names no failure
    (``TOOL_CALLS``, which neither current caller passes).
    """
    answer = getattr(parsed, "agent_response", None)
    if not isinstance(answer, str) or answer.strip():
        return parsed
    text = synthesized_agent_response(stop_reason)
    if text is None:
        return parsed
    synthesized = parsed.model_copy(update={"agent_response": text})
    synthesized._agent_response_synthesized = True
    logger.warning(
        "agent_response_synthesized",
        extra={
            "schema": type(parsed).__name__,
            "stop_reason": stop_reason.value,
        },
    )
    return synthesized


#: State fields the server never applies (#2811): ``outcome`` is recomputed by
#: ``determine_turn_outcome``, which takes no model value; the engine builds
#: ``case.working_conclusion`` itself; ``evidence_quality_issues`` is only
#: logged; and nothing reads ``final_summary_update``, ``documentation_links``
#: or ``solution_feedback``. A prune of one loses nothing, so it is not a
#: ``PARTIAL`` drop.
_UNAPPLIED_STATE_FIELDS = frozenset(
    {
        "outcome",
        "working_conclusion",
        "evidence_quality_issues",
        "final_summary_update",
        "documentation_links",
        "solution_feedback",
    }
)


def _loses_an_applied_update(path: str) -> bool:
    """Whether a pruned *path* lies under an applied ``state_updates`` field."""
    head, _, rest = path.partition(".")
    field = re.split(r"[.\[]", rest, maxsplit=1)[0]
    return head == "state_updates" and field not in _UNAPPLIED_STATE_FIELDS


#: Prune passes before the ladder falls to step 3. Each pass that goes on
#: pruned something, so the body shrinks and the loop ends by itself; a pass is
#: needed per model level a prune climbs, because pruning a value can fail the
#: validator of the model holding it (a fulfilled need whose only id was
#: pruned, #3020). The response schemas nest at most two models below the
#: response (state update, then entry), so the value and those two levels
#: take three passes; a body that needs more falls to step 3.
_PRUNE_PASSES = 3


def _partial_drop(dropped: list[str]) -> Optional[StateDrop]:
    """``PARTIAL`` when a pruned path lies under an applied state field."""
    return (
        StateDrop.PARTIAL if any(_loses_an_applied_update(p) for p in dropped) else None
    )


def _validate_with_degradation(content_obj, schema_model, *, pre_drop=None):
    """Validate LLM structured output, degrading gracefully instead of 500ing.

    Parse-time cross-field validators (e.g. ``evidence_need_updates`` state
    ``FULFILLED`` requires ``fulfilling_evidence_ids``) reject the WHOLE
    response object when a single sub-record is malformed — which 500s the
    turn before any milestone logic runs (the surgical strip can't help: that
    operates post-parse). This is the general never-500 backstop for that
    class (redesign §9 / the deferred "S4" item):

    1. Try to validate as-is.
    2. On failure, PRUNE what the ValidationError points at (keyed off the
       error ``loc`` paths — general, not per-invariant) and re-validate: the
       list entry for a ``loc`` with an index; for one without, the deepest
       OPTIONAL sub-object on its path (nulled — ``root_cause_conclusion``,
       ``milestones``; fm#1502), or else the state field
       it falls under (deleted, so it takes its default — ``outcome``, a
       ``documentation_links`` string). An invalid state field costs that
       field and nothing else, whether it arrived in the object or as a
       leaked sibling; everything else on the turn survives. Prune and
       re-validate repeat while a pass prunes something, at most
       ``_PRUNE_PASSES`` times: a prune can fail the model that held the
       value (a fulfilled need whose only id was pruned loses the need too).
    3. If it still fails (an error on no prunable path), drop
       ``state_updates`` entirely and keep the conversational
       ``agent_response`` — the turn survives as a conversational reply
       rather than a 500. The ladder always receives ``state_updates`` as an
       object (``_normalize_state_updates``), and the state models have no
       required field and no model validator that can reject, so step 2
       places every error inside it within the passes the schemas need. No
       engine schema reaches this rung, or the blanked-answer rung that also
       drops ``state_updates``, today; both stay as backstops for an error
       the prune step cannot place under ``state_updates``.
    4. If even that fails, re-raise the original error (truly unrecoverable):
       an error outside ``state_updates`` that step 2 cannot place, such as a
       ``suggested_follow_ups`` that is a number.

    An out-of-range confidence usually never reaches step 2: the schema's
    validators rescale a percentage, coerce a bool, or drop the field of an
    update-shaped record inside Pydantic (fm#1502). They report through the
    validation context, and ``_account_confidence`` turns the successful
    attempt's reports into the field-level counter, the body's ``repaired``
    outcome and the turn's ``validation_repairs``. Only an unrepairable
    value on an ADD-shaped record raises, and step 2 prunes that record.

    Upstream remains the real fix: provider-native constrained generation so
    the LLM cannot emit the invalid shape ([[project-llm-structured-output-strategy]]).
    This is the backstop, not a per-variant patch.

    Every return marks what was lost of ``state_updates`` (#2811): ``WHOLE``
    at step 3, at the blanked-answer rung that drops them, and when
    *pre_drop* (``_normalize_state_updates``' marker) says they were lost
    before validation; ``PARTIAL`` when step 2 pruned a path under an applied
    state field (not ``_UNAPPLIED_STATE_FIELDS``) or *pre_drop* is ``PARTIAL``. ``WHOLE`` wins.
    """

    def _record(outcome: str):
        _record_schema_validation(schema_model, outcome)

    def _exit(parsed, repairs, original_error, drop=None):
        parsed = _account_confidence(parsed, repairs, original_error)
        if pre_drop is StateDrop.WHOLE or drop is None:
            drop = pre_drop or drop
        if drop is not None and "_state_drop" in getattr(
            type(parsed), "__private_attributes__", {}
        ):
            parsed._state_drop = drop
        return parsed

    def _validate(obj):
        # One attempt, with its OWN repair sink: validators report through
        # the validation context (fm#1502), and an attempt that fails must
        # report nothing — only the attempt whose result is returned counts.
        sink: list[ConfidenceRepair] = []
        parsed = schema_model.model_validate_json(
            json.dumps(obj), context={CONFIDENCE_REPAIRS_CONTEXT_KEY: sink}
        )
        return parsed, sink

    try:
        parsed, repairs = _validate(content_obj)
        # A repair happens INSIDE Pydantic, so this is a first-try success
        # either way — and a body whose confidences were rewritten is not
        # one the model got right. ``repaired`` only when every action kept
        # the model's meaning; a dropped field or a link value set aside for
        # ingest discarded something, which is what ``pruned`` counts.
        _record(
            "clean"
            if not repairs
            else (
                "repaired"
                if all(r.action in MEANING_PRESERVING_ACTIONS for r in repairs)
                else "pruned"
            )
        )
        return _exit(parsed, repairs, None)
    except ValidationError as original_error:
        # ``dropped`` is every pass's paths, read for PARTIAL by field name;
        # the log keeps each pass's own list, whose indexes count positions
        # in the body that pass pruned.
        pruned, dropped, by_pass = content_obj, [], []
        error = original_error
        for _ in range(_PRUNE_PASSES):
            pruned, newly, unhandled = _prune_invalid_sub_records(
                pruned, error, schema_model
            )
            if not newly:
                break
            dropped += newly
            by_pass.append(newly)
            try:
                parsed, repairs = _validate(pruned)
            except ValidationError as again:
                error = again  # a prune can fail what held it: prune again
                continue
            logger.warning(
                "structured_output_degraded: pruned invalid sub-record(s) "
                f"by pass {by_pass} from {schema_model.__name__} and continued "
                "(parse-time validator). Turn preserved.",
                extra={"schema": schema_model.__name__, "pruned_by_pass": by_pass},
            )
            _record("pruned")
            return _exit(parsed, repairs, original_error, _partial_drop(dropped))
        partial = _partial_drop(dropped)

        # What the prune step removed stays removed below: the fallback
        # rungs build on the pruned body, so a record already quarantined
        # outside ``state_updates`` (an ``evidence_trail`` conclusion)
        # cannot come back and fail the rung that drops everything else.
        base = pruned if dropped else content_obj

        # Last resort: keep the response text, drop all structured updates.
        if isinstance(content_obj, dict) and content_obj.get("state_updates"):
            fallback = {**base, "state_updates": {}}
            try:
                parsed, repairs = _validate(fallback)
                # The prune path already logs its locs ("Turn preserved"); this
                # branch is reached only when an error the prune step could
                # not place remains (no walkable list index, no optional
                # sub-object or state field on its path) — log exactly those so each
                # fallback is self-diagnosing (was it correctly non-prunable,
                # or a prune gap?). Reference: S4 backstop observability.
                non_prunable = [
                    (list(e.get("loc", ())), e.get("type", "")) for e in unhandled
                ]
                logger.warning(
                    "structured_output_degraded: dropped all state_updates from "
                    f"{schema_model.__name__} after an unrepairable validation "
                    f"error — conversational fallback (no 500). "
                    f"Non-prunable errors: {non_prunable}",
                    extra={
                        "schema": schema_model.__name__,
                        "non_prunable_errors": non_prunable,
                    },
                )
                _record("state_dropped")
                return _exit(parsed, repairs, original_error, StateDrop.WHOLE)
            except ValidationError:
                pass

        # Rung: the model omitted the required user-facing agent_response
        # ITSELF (observed on gemini-3.5-flash resolution turns) — the rungs
        # above preserve agent_response and so cannot help. Fill it with ""
        # so a turn whose state_updates are otherwise valid survives
        # instead of 500ing. The conclusion stays the model's own (its
        # state_updates).
        # Fire when agent_response is MISSING or non-string (None, or a
        # malformed 0/[]/false the schema rejects) — i.e. not a usable reply.
        #
        # This rung is STRUCTURAL ONLY and writes no text (#1442). It used
        # to fill a fabricated "I've updated the investigation..." reply,
        # the same one for every cause, because this helper sees only the
        # parsed dict — never the provider's stop reason, which is what
        # says WHY there is no answer. Wording is now chosen one frame up
        # by ``_synthesize_agent_response``, which holds the response
        # envelope. That also REVERSES a decision this comment used to
        # record ("a model-provided "" is never overwritten"): an empty
        # answer is now named there, keyed on the stop reason, together
        # with the missing one this rung blanks — deliberately, because the
        # engine is the layer that can say why, and the service's blind
        # backstop is not where empty answers should be named.
        if isinstance(content_obj, dict) and not isinstance(
            content_obj.get("agent_response"), str
        ):
            placeholder = ""
            # Prefer keeping the model's state_updates; only DROP them as a
            # last resort — and say so, so a state-update loss is never logged
            # as a mere field-fill.
            for state_dropped, candidate in (
                (False, base),
                (True, {**base, "state_updates": {}}),
            ):
                try:
                    patched = {**candidate, "agent_response": placeholder}
                    parsed, repairs = _validate(patched)
                    logger.warning(
                        "structured_output_degraded: blanked missing "
                        f"agent_response on {schema_model.__name__} (model "
                        "omitted the required user-facing field)"
                        + (
                            " AND dropped all state_updates (unrepairable)"
                            if state_dropped
                            else ""
                        )
                        + " — turn preserved, no 500.",
                        extra={
                            "schema": schema_model.__name__,
                            "state_updates_dropped": state_dropped,
                        },
                    )
                    _record(
                        "response_synthesized_state_dropped"
                        if state_dropped
                        else "response_synthesized"
                    )
                    return _exit(
                        parsed,
                        repairs,
                        original_error,
                        StateDrop.WHOLE if state_dropped else partial,
                    )
                except ValidationError:
                    continue

        _record("failed")
        raise original_error


def _prune_invalid_sub_records(content_obj, error, schema_model=None):
    """Remove the sub-records a ValidationError flags.

    Returns ``(obj, pruned_paths, unhandled_errors)``.

    - A ``loc`` carrying a list index — ``('state_updates',
      'evidence_to_add', 0, 'source_file_id')`` or ``(..., 0)`` — prunes the
      entry at the DEEPEST index, walking any shallower index on the way
      (#3020). General across any list field. A path that cannot be walked
      reports its errors as unhandled.
    - A ``loc`` with no index is placed on the deepest OPTIONAL sub-object
      along its path, read from ``schema_model``, and that sub-object is
      set to ``None`` — ``('state_updates', 'root_cause_conclusion',
      'likelihood')`` nulls ``root_cause_conclusion`` (fm#1502). Absence is
      what an optional sub-object means when the model has nothing to say.
    - Any other ``loc`` under a state field — ``('state_updates', 'outcome')``
      for any value outside its enum, ``('state_updates',
      'documentation_links')`` for a string where a list belongs — DELETES
      that field from ``state_updates``, so the field takes its default. It
      keys on ``loc[1]`` naming a non-required field of the response's
      state-update model, not on the ``loc``'s length: a non-nullable
      ``Union``'s error carries a trailing member tag, and a sub-object with
      a ``default_factory`` reports a deeper ``loc``; both delete the field at
      ``loc[1]``. The key is deleted rather than set to ``None``: a ``None``
      would read as a value the model sent.

    Each rung costs the entry, sub-object or field that carried the error and
    nothing else, where the next rung would drop every ``state_updates``. A
    field is reported as ``state_updates.<field>``. What none of them places
    — an error on ``state_updates`` itself, or outside it — is returned as
    unhandled and falls through as before.

    Without ``schema_model`` only list entries are pruned.
    """
    import copy

    obj = copy.deepcopy(content_obj)
    state_model = _state_model_of(schema_model) if schema_model is not None else None
    to_remove: dict[tuple, list[dict]] = {}
    to_null: set[tuple] = set()
    to_delete: dict[str, list[dict]] = {}
    unhandled: list[dict] = []
    for err in error.errors():
        loc = tuple(err.get("loc", ()))
        int_positions = [i for i, part in enumerate(loc) if isinstance(part, int)]
        if int_positions:
            to_remove.setdefault(loc[: int_positions[-1]], []).append(err)
            continue
        prefix = (
            _optional_sub_record_prefix(schema_model, loc)
            if schema_model is not None
            else None
        )
        if prefix is not None:
            to_null.add(prefix)
            continue
        field = _invalid_state_field(state_model, loc)
        if field is not None:
            to_delete.setdefault(field, []).append(err)
        else:
            unhandled.append(err)

    dropped: list[str] = []
    # Deepest first: a prune inside an entry never shifts the index a
    # shallower path walks, so no entry is pruned in another's place (#3020).
    for list_path, errs in sorted(to_remove.items(), key=lambda kv: -len(kv[0])):
        node = obj
        for key in list_path:
            if (isinstance(node, dict) and key in node) or (
                isinstance(node, list) and isinstance(key, int) and 0 <= key < len(node)
            ):
                node = node[key]
            else:
                node = None
                break
        if not isinstance(node, list):
            unhandled.extend(errs)
            continue
        path_str = "".join(
            f"[{p}]" if isinstance(p, int) else f".{p}" for p in list_path
        ).lstrip(".")
        for idx in sorted({e["loc"][len(list_path)] for e in errs}, reverse=True):
            if 0 <= idx < len(node):
                del node[idx]
                dropped.append(f"{path_str}[{idx}]")

    # Shortest first, so a sub-object inside one already nulled is skipped
    # (its parent is None by then) rather than reported twice.
    for path in sorted(to_null, key=len):
        parent = obj
        for key in path[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if isinstance(parent, dict) and parent.get(path[-1]) is not None:
            parent[path[-1]] = None
            dropped.append(".".join(str(p) for p in path))

    state = obj.get("state_updates") if isinstance(obj, dict) else None
    for field, errs in to_delete.items():
        if isinstance(state, dict) and field in state:
            del state[field]
            dropped.append(f"state_updates.{field}")
        else:
            unhandled.extend(errs)
    return obj, dropped, unhandled


def _invalid_state_field(state_model, loc) -> Optional[str]:
    """The state field a ``loc`` with no list index falls under, if any.

    ``loc[1]`` when ``loc[0]`` is ``state_updates`` and ``loc[1]`` names a
    field of *state_model* that is not required, so deleting it restores a
    default; ``None`` otherwise, including an error on ``state_updates``
    itself.
    """
    if state_model is None or len(loc) < 2 or loc[0] != "state_updates":
        return None
    field = state_model.model_fields.get(loc[1]) if isinstance(loc[1], str) else None
    if field is None or field.is_required():
        return None
    return loc[1]


def _optional_sub_record_prefix(schema_model, loc) -> Optional[tuple]:
    """The deepest prefix of ``loc`` naming an ``Optional[BaseModel]`` field.

    Walks the field annotations from ``schema_model`` down the string parts
    of ``loc``; stops at the first part that is not a model field or whose
    type is not a model. ``None`` when no optional sub-object lies on the
    path.

    Reads resolved annotations only: a quoted forward reference pydantic
    left unresolved would hide the sub-object it names, and the error would
    cost more than that sub-object — the whole state field it falls under,
    or every ``state_updates`` outside one. ``test_confidence_repair_1502``'s
    census fails if any field reachable from an engine schema carries one.
    """
    model = schema_model
    best: Optional[tuple] = None
    for depth, part in enumerate(loc):
        fields = getattr(model, "model_fields", None)
        if not isinstance(part, str) or not fields or part not in fields:
            break
        annotation = fields[part].annotation
        nullable = False
        if typing.get_origin(annotation) in (typing.Union, types.UnionType):
            args = typing.get_args(annotation)
            members = [a for a in args if a is not type(None)]
            nullable = len(members) < len(args)
            annotation = members[0] if len(members) == 1 else None
        if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
            break
        if nullable:
            best = tuple(loc[: depth + 1])
        model = annotation
    return best


def _account_confidence(parsed, repairs, original_error):
    """Make the confidence actions behind ``parsed`` observable (fm#1502).

    ``repairs`` are what the successful attempt's validators reported;
    ``original_error``, when the ladder degraded, carries the unrepairable
    ADD-shaped values whose records the ladder pruned. Each action is
    counted on ``faultmaven_schema_field_repairs_total`` and kept on the
    response for the apply step to write onto the turn's
    ``validation_repairs``. A link value set aside for ingest is neither:
    ingest counts what it decides.
    """
    kept = [r for r in repairs if r.action is not ConfidenceAction.SET_ASIDE]
    if original_error is not None:
        for err in original_error.errors():
            if err.get("type") != CONFIDENCE_UNREPAIRABLE:
                continue
            ctx = err.get("ctx") or {}
            kept.append(
                ConfidenceRepair(
                    schema=str(ctx.get("schema", "?")),
                    field=str(ctx.get("field", "?")),
                    action=ConfidenceAction.PRUNED,
                    raw=err.get("input"),
                    where=".".join(str(p) for p in err.get("loc", ())),
                )
            )
    if not kept:
        return parsed
    for repair in kept:
        count_confidence_repair(repair)
    logger.warning(
        "structured_output_confidence_repaired",
        extra={
            "schema": type(parsed).__name__,
            "repairs": [
                r.note(f"<{type(r.raw).__name__}, raw_len={len(str(r.raw))}>")
                for r in kept
            ],
        },
    )
    if "_confidence_repairs" in getattr(type(parsed), "__private_attributes__", {}):
        parsed._confidence_repairs = kept
    return parsed


def _log_dropped_fields(
    raw: Any,
    parsed: Any,
    schema_model: Any,
) -> None:
    """Log when the LLM emitted top-level or state_updates fields that
    the schema doesn't accept (and thus silently dropped). One log line
    per dropped field — feed observability/quarterly review.

    TODO: walk depth limited to top-level + state_updates. Drops nested
    deeper (e.g., state_updates.hypotheses_to_add[].some_unknown_field)
    are invisible. Generalize to recursive descent if state schemas
    grow more nested or if the runtime signal misses real drift.
    """
    try:
        top_known = set(getattr(schema_model, "model_fields", {}).keys())
        if isinstance(raw, dict):
            top_dropped = [k for k in raw.keys() if k not in top_known]
            for k in top_dropped:
                logger.warning(
                    "structured_output_dropped_field",
                    extra={
                        "schema": schema_model.__name__,
                        "level": "top",
                        "field": k,
                    },
                )

            # Walk one level into state_updates (the most common drop site).
            state_updates = raw.get("state_updates")
            if isinstance(state_updates, dict):
                su_field = getattr(schema_model, "model_fields", {}).get(
                    "state_updates"
                )
                su_schema = getattr(su_field, "annotation", None) if su_field else None
                su_known = (
                    set(getattr(su_schema, "model_fields", {}).keys())
                    if su_schema
                    else set()
                )
                if su_known:
                    for k in state_updates.keys():
                        if k not in su_known:
                            logger.warning(
                                "structured_output_dropped_field",
                                extra={
                                    "schema": getattr(su_schema, "__name__", "?"),
                                    "level": "state_updates",
                                    "field": k,
                                },
                            )
    except Exception:
        # Logging must never break the response path.
        logger.debug("dropped-field detection failed", exc_info=True)


def _parse_text_as_schema(
    text: str,
    schema_model: Any,
    *,
    cut: bool = False,
) -> BaseInteractionResponse:
    """Parse free-form LLM text as a schema instance.

    Last-resort path used when a provider ignores tool_choice=required and
    emits the structured response inline as text (often wrapped in a
    ```json fence). Mirrors the markdown stripping + nested-JSON +
    enum-fix logic in _generate_structured_output's single-shot path.

    Raises ValueError if the parsed object is structurally valid but
    semantically empty (e.g., agent_response blank). This guards against
    false positives where prose happens to embed a JSON block that fits
    the schema but doesn't represent a real response — those should
    escalate to the non-tool fallback path, not be returned as-is.

    *cut* is as in :func:`_parse_schema_tool_call`.
    """
    content_obj = loads_llm_json(text)
    content_obj = _parse_nested_json(content_obj, schema_model)
    # A strict parse proves the object closed, so the cut cannot mark it lost.
    content_obj, pre_drop = _normalize_state_updates(content_obj, schema_model, cut=cut)
    schema_dict = schema_model.model_json_schema()
    content_obj = _fix_enum_violations(
        content_obj,
        schema_dict,
        root_defs=schema_dict.get("$defs"),
    )
    parsed = _validate_with_degradation(content_obj, schema_model, pre_drop=pre_drop)
    _log_dropped_fields(content_obj, parsed, schema_model)

    # Semantic guard: agent_response is the user-facing payload of every
    # BaseInteractionResponse subclass. An empty value means the recovered
    # JSON was structurally valid but contained no actual response — most
    # likely we picked up an example block from the LLM's prose. Reject
    # it so the caller escalates to the non-tool fallback path instead of
    # surfacing an empty bubble to the user.
    agent_response = getattr(parsed, "agent_response", None)
    if not agent_response or not str(agent_response).strip():
        raise ValueError(
            "parsed schema has empty agent_response — likely a prose-embedded "
            "JSON example, not a real response"
        )
    return parsed


# The one shape a leaked state_updates takes: a single open parameter tag whose
# value runs to the end of the string. The provider ends the tool argument at
# the model's first inner ``</parameter>``, so the received string never holds
# a closer, and any later sibling arrives as a top-level argument instead.
_LEAKED_PARAMETER = re.compile(
    r'\A\s*<parameter name="([A-Za-z_][A-Za-z0-9_]*)">(.*)\Z', re.DOTALL
)


def _unwrap_optional(annotation: Any) -> Any:
    """*annotation* with one ``Optional`` layer removed: the sole non-``None``
    member of a union, ``None`` for a union of several, else *annotation*."""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(annotation) if a is not type(None)]
        return members[0] if len(members) == 1 else None
    return annotation


def _model_in(annotation: Any) -> Optional[type]:
    """The ``BaseModel`` subclass *annotation* names, unwrapped from
    ``Optional``; ``None`` when it is anything else."""
    inner = _unwrap_optional(annotation)
    if isinstance(inner, type) and issubclass(inner, BaseModel):
        return inner
    return None


def _item_of(annotation: Any) -> Any:
    """The item annotation of a list-like *annotation* (``Optional[List[X]]``
    gives ``X``); ``None`` when it is not a sequence of one type."""
    inner = _unwrap_optional(annotation)
    if typing.get_origin(inner) in (list, tuple, set, frozenset):
        args = typing.get_args(inner)
        return args[0] if args else None
    return None


def _state_model_of(schema_model: Any) -> Optional[type]:
    """The model class of *schema_model*'s ``state_updates`` field.

    The field's annotation, unwrapped from ``Optional``; ``None`` unless that
    is a ``BaseModel`` subclass.
    """
    fields = getattr(schema_model, "model_fields", None)
    if not isinstance(fields, dict) or "state_updates" not in fields:
        return None
    return _model_in(fields["state_updates"].annotation)


def _recover_leaked_parameter(content_obj: dict, schema_model: Any) -> Optional[dict]:
    """Recover a ``state_updates`` string that is the leaked parameter form.

    ``claude-opus-5`` can return the schema tool's ``state_updates`` as
    ``<parameter name="K">VALUE``: one open tag, no closer, the value running
    to the end of the string, with any later state field leaked to the top
    level of the arguments. Returns ``{K: value}`` plus those leaked siblings,
    which are MOVED out of *content_obj*; returns ``None`` (and leaves
    *content_obj* untouched) unless the string is exactly that form, VALUE
    holds no other parameter tag, and K is a field of the response's
    state-update model.

    Every leaked sibling is lifted, whatever its value: the ladder decides
    what an invalid one costs, as it does for the same value inside a
    delivered object. A list entry it rejects is pruned alone, a typo in a
    property that carries a direct ``enum`` is corrected first
    (:func:`_fix_enum_violations`), and any other invalid state field costs
    that field and nothing else (:func:`_prune_invalid_sub_records`), so a bad
    sibling can never cost K.

    VALUE is raw XML text, not a JSON value, so it goes through
    :func:`_decode_against` as XML text (``xml_text=True``, VALUE's own string
    only). It is kept as raw text (stripped) when the field accepts it as text
    — a text field, an enum, anything Pydantic reads from a string — so a text
    field keeps ``null``, ``42`` or ``{"a": 1}`` verbatim (#1799); otherwise
    it is JSON-decoded, and what it decodes to is decoded like any delivered
    value. A VALUE that cannot be decoded is kept as raw text too (#1823), and
    the ladder decides what it costs: it costs K alone, never the siblings
    lifted beside it.
    """
    su = content_obj.get("state_updates")
    if not isinstance(su, str):
        return None
    state_model = _state_model_of(schema_model)
    if state_model is None:
        return None
    match = _LEAKED_PARAMETER.match(su)
    if match is None:
        return None
    key, value = match.group(1), match.group(2)
    if "<parameter" in value or "</parameter" in value:
        return None
    field = state_model.model_fields.get(key)
    if field is None:
        return None

    decoded = _decode_against(value.strip(), field.annotation, xml_text=True)

    result: dict = {key: decoded}
    for k in list(content_obj):
        if (
            k != "state_updates"
            and k not in schema_model.model_fields
            and k in state_model.model_fields
            and k not in result
        ):
            result[k] = content_obj.pop(k)
    return result


def _recover_leaked_json(
    content_obj: dict, schema_model: Any, field: str = "state_updates"
) -> tuple:
    """``(STATE, rest_lost)`` from a ``state_updates`` string that is a JSON object
    holding an applied state field with the response leaked after it,
    ``{STATE},"evidence_trail":{…},…}`` (#3249), else ``(None, False)``. A rest of
    ``,`` plus members that parse as one object lifts each into *content_obj* (a
    response field the arguments lack and its field takes) or STATE (a state field
    it lacks). *rest_lost*: a rest that does not lift could carry state.

    For *field* ``check_readings`` (#3597) the value itself is dropped, STATE holds
    the leaked state fields alone, a leaked ``state_updates`` lifts too, and so does
    a rest that is one ``<parameter name="K">VALUE`` after the value's closer."""
    readings = field == "check_readings"
    su = content_obj.get(field)
    state_model = _state_model_of(schema_model)
    if not isinstance(su, str) or state_model is None:
        return None, False
    text = su.strip()
    try:
        state, end = json.JSONDecoder(strict=False).raw_decode(text)
    except (json.JSONDecodeError, RecursionError):
        return None, readings and "state_updates" in text
    ok, state = _bounded({} if readings else state)
    applied = state_model.model_fields.keys() - _UNAPPLIED_STATE_FIELDS
    if not readings and not (ok and isinstance(state, dict) and state.keys() & applied):
        return None, False
    tag = _LEAKED_PARAMETER.match(re.sub(r"\A(\s*</\w+>)+", "", text[end:]))
    if readings and tag and "<parameter" not in tag[2]:  # as the JSON member it is
        member = {tag[1]: tag[2].strip().removesuffix("</parameter>")}
        text, end = "," + json.dumps(member)[1:], 0
    rest = text[end:].lstrip()
    lifts, tail = _decode_whole_json("{" + rest[1:]) if rest[:1] == "," else (False, {})
    if readings and not lifts and rest[:1] == ",":  # the body's own "}" is outside
        lifts, tail = _decode_whole_json("{" + rest[1:] + "}")
    fields = schema_model.model_fields
    for k, v in tail.items() if lifts else ():
        if k != "state_updates" and k in fields:
            v = _decode_against(v, fields[k].annotation)
            try:  # lifted only where its field takes it, so it cannot fail the turn
                schema_model.model_validate_json(json.dumps({**_TAKES, k: v}))
            except ValidationError:
                continue
            content_obj.setdefault(k, v)
        elif k == "state_updates" and readings and content_obj.get(k) is None:
            content_obj[k] = _decode_against(v, state_model) if type(v) is dict else v
        elif k in state_model.model_fields and k not in state:
            state[k] = v
    lost = not lifts and _could_carry_state(rest, schema_model)
    return _decode_against(state, state_model), lost


_TAKES = {"agent_response": "x", "state_updates": {}}


def _settle_check_readings(content_obj: dict, schema_model: Any, cut: bool) -> bool:
    """Lift what leaked into ``check_readings`` unless *cut*, and drop a value the
    body's own parse would refuse (#3597). True when it took the missing state."""
    value, lost = content_obj.get("check_readings"), False
    if value is None or "check_readings" not in schema_model.model_fields:
        return False
    if not cut:
        state, lost = _recover_leaked_json(content_obj, schema_model, "check_readings")
        own = content_obj.get("state_updates") or {}
        if state and isinstance(own, dict):
            content_obj["state_updates"] = {**state, **own}
    try:
        body = json.dumps({**_TAKES, "check_readings": value})
        schema_model.model_validate_json(body)
    except (ValidationError, RecursionError):
        content_obj["check_readings"] = None
    return lost and content_obj.get("state_updates") is None


def _normalize_state_updates(
    content_obj: Any,
    schema_model: Any,
    *,
    cut: bool = False,
    cut_may_truncate: bool = False,
) -> tuple[Any, Optional[StateDrop]]:
    """Settle ``state_updates`` before validation; count every repair.

    A string that is the leaked parameter form (:func:`_recover_leaked_parameter`)
    is recovered, with its leaked siblings lifted back in, as is a JSON object
    with fields leaked after it (:func:`_recover_leaked_json`), unless the provider
    reported the response *cut* at ``max_tokens``: a cut value looks exactly
    like the real unclosed form, so it is never recovered. Any other non-blank
    string, and any string in a cut response (a blank one included), becomes
    ``{}`` so the schema defaults apply, counted as ``string_dropped`` (warned with its ``form``); a blank
    one is lost state, and marked, only when *cut_may_truncate*. A non-empty
    list (including a string that decoded to one) becomes ``{}`` too, counted
    as ``non_object_dropped``, so it can never fail the turn. Both warn. A list is lost state, and so is
    a string that could have carried a state field: one holding ``{`` or an
    applied state field's name, or any string when *cut_may_truncate*. A
    filler string (``"none"``, ``"N/A"``) carried no update.

    A value that cannot have carried a state field — missing, ``null``, a
    blank string in a response that was not cut, ``[]``, a number or a bool —
    becomes ``{}`` and is counted as ``absent_defaulted``, without a warning:
    nothing was lost, unless *cut_may_truncate*, where a missing or ``null``
    value is lost state (the cut can have taken it), or it was lost in
    ``check_readings`` (:func:`_settle_check_readings`). A value that is already an
    object is left alone and not counted.

    *cut_may_truncate* says the body is provider-built tool input the provider
    reported cut, which can be partial and still parse. A text body parsed
    strictly is never partial, so its callers leave it false whatever *cut*
    says.

    ``xml_recovered`` and ``json_recovered`` count a recovery, not a validated body: validation comes
    after this and is counted on ``faultmaven_schema_validation_total``.

    Returns the object with ``StateDrop.WHOLE`` when the value it replaced was
    lost state, ``PARTIAL`` when a recovered JSON object lost a rest that could
    carry state (warned), else ``None``; the caller passes it to the ladder (#2811).
    """
    if not isinstance(content_obj, dict):
        return content_obj, None
    readings_lost = _settle_check_readings(content_obj, schema_model, cut)
    su = content_obj.get("state_updates")
    schema_name = getattr(schema_model, "__name__", str(schema_model))
    if isinstance(su, dict):
        return content_obj, None
    rest_lost = False
    if isinstance(su, str) and (cut or su.strip()):
        recovered = None
        if not cut:
            recovered = _recover_leaked_parameter(content_obj, schema_model)
            repair = "xml_recovered"
            if recovered is None:
                recovered, rest_lost = _recover_leaked_json(content_obj, schema_model)
                repair = "json_recovered"
        lost = recovered is None and (
            cut_may_truncate or _could_carry_state(su, schema_model)
        )
        if recovered is None or rest_lost:
            note = "coerced to {}, " + ("state lost" if lost else "no state field")
            logger.warning(
                "structured_output_state_updates_dropped: state_updates for %s "
                "arrived as a string in no wholly recoverable form; %s",
                schema_name,
                "object kept, state partly lost" if rest_lost else note,
                extra={
                    "schema": schema_name,
                    "length": len(su),
                    "cut": cut,
                    "form": _string_form(su),
                },
            )
        if recovered is not None:
            content_obj["state_updates"] = recovered
        else:
            content_obj["state_updates"] = {}
            repair = "string_dropped"
    elif isinstance(su, list) and su:
        logger.warning(
            "structured_output_state_updates_dropped: state_updates for %s "
            "arrived as %s, not an object; coerced to {} (state lost)",
            schema_name,
            type(su).__name__,
            extra={"schema": schema_name, "type": type(su).__name__},
        )
        content_obj["state_updates"] = {}
        repair = "non_object_dropped"
        lost = True
    else:
        # Missing, null, a blank string in a response that was not cut, [], a
        # number or a bool: nothing that could have carried a state field, so
        # nothing is lost, unless a cut or ``check_readings`` took a missing or
        # null value.
        content_obj["state_updates"] = {}
        repair = "absent_defaulted"
        lost = readings_lost or (cut_may_truncate and su is None)
    schema_state_updates_repairs_total.labels(
        schema=response_schema_label(schema_name), repair=repair
    ).inc()
    drop = StateDrop.PARTIAL if rest_lost else None
    return content_obj, (StateDrop.WHOLE if lost else drop)


def _could_carry_state(text: str, schema_model: Any) -> bool:
    """Whether a ``state_updates`` string could have carried a state field: it
    holds ``{`` or the name of one of *schema_model*'s applied state fields."""
    state_model = _state_model_of(schema_model)
    names = set(state_model.model_fields) if state_model is not None else set()
    return "{" in text or any(n in text for n in names - _UNAPPLIED_STATE_FIELDS)


STATE_UPDATES_DROP_FORMS = tuple(
    "leaked_parameter_nested leaked_parameter_other json_object_trailing_unparsed"
    " json_non_object json_unclosed fenced text".split()
)


def _string_form(text: str) -> str:
    """The structural form of a dropped string, one of ``STATE_UPDATES_DROP_FORMS``."""
    match = _LEAKED_PARAMETER.match(text)
    if match is not None:
        nested = "<parameter" in match.group(2)
        return "leaked_parameter_nested" if nested else "leaked_parameter_other"
    stripped = text.strip()
    if stripped.startswith("```"):
        return "fenced"
    if stripped[:1] not in ("{", "[", '"'):
        return "text"
    try:
        value, _ = json.JSONDecoder(strict=False).raw_decode(stripped)
    except (json.JSONDecodeError, RecursionError):
        return "json_unclosed"
    if isinstance(value, dict):
        return "json_object_trailing_unparsed"
    return "json_non_object"


#: Deeper than any engine schema nests (about six levels). A decoded value past
#: it is not decodable: from about 200 levels pydantic's own recursion limit
#: reports an error with an empty location, which the ladder cannot place and
#: so costs every state field, and from about 500 the ladder's ``deepcopy``
#: raises. The decoder itself refuses only past about 1000.
_MAX_DECODED_DEPTH = 64


def _bounded(decoded: Any) -> tuple[bool, Any]:
    """``(True, decoded)``, or ``(False, None)`` when *decoded* nests deeper
    than ``_MAX_DECODED_DEPTH``: every decode's result passes through here."""
    if depth_exceeds(decoded, _MAX_DECODED_DEPTH):
        return False, None
    return True, decoded


def _decode_whole_json(text: str) -> tuple[bool, Any]:
    """``(True, value)`` when *text*, parsed whole with no repair, is one JSON
    value within the depth bound; ``(False, None)`` otherwise.

    The decode a text position gets (:func:`_decode_against`): a repair could
    turn prose that opens with a bracket into JSON, so none is tried there.
    """
    try:
        return _bounded(json.loads(text, strict=False))
    except (json.JSONDecodeError, TypeError, RecursionError):
        return False, None


def _decode_json_text(text: str) -> tuple[bool, Any]:
    """``(True, value)`` when *text* decodes as JSON, after two repairs;
    ``(False, None)`` otherwise.

    Not decodable either: a value nested deeper than ``_MAX_DECODED_DEPTH``, or
    too deep for the decoder itself. Every parse is ``strict=False``, as the
    outer parse of the arguments is: a model writes raw newlines and tabs into
    the strings of a JSON-encoded list, and a strict parse would drop the list.

    Fireworks/DeepSeek V3 leak XML tool-call format artifacts, so before giving
    up:

    Pass 1: strip trailing XML closing tags (e.g. ``</parameter></invoke>``).
    Pass 2: for JSON containers, truncate at the last valid terminator to
            handle stray closing braces/brackets (e.g. ``"[...]}"``).
    """
    try:
        return _bounded(json.loads(text, strict=False))
    except (json.JSONDecodeError, TypeError, RecursionError):
        pass
    stripped_obj = text.strip()

    # Pass 1 - XML closing tags
    stripped = re.sub(r"(\s*</\w+>)+\s*$", "", stripped_obj)
    if stripped != stripped_obj:
        try:
            return _bounded(json.loads(stripped, strict=False))
        except (json.JSONDecodeError, TypeError, RecursionError):
            pass

    # Pass 2 - truncate at last valid JSON container terminator
    if stripped_obj:
        first_ch = stripped_obj[0]
        search_ch = "]" if first_ch == "[" else "}" if first_ch == "{" else None
        if search_ch:
            last_pos = stripped_obj.rfind(search_ch)
            if last_pos > 0:
                candidate = stripped_obj[: last_pos + 1]
                if candidate != stripped_obj:
                    try:
                        return _bounded(json.loads(candidate, strict=False))
                    except (json.JSONDecodeError, TypeError, RecursionError):
                        pass
    return False, None


# One TypeAdapter per annotation, keyed on the annotation object itself.
_TEXT_ADAPTERS: dict = {}


def _accepts_text(annotation: Any, text: str) -> bool:
    """Whether *annotation* takes *text* as a string, as Pydantic reads it.

    Validates against the bare annotation, so what runs is what the annotation
    itself carries. A ``BeforeValidator`` nested inside it runs
    (``Optional[IdRef]``'s ``_coerce_bare_int_to_new_index``); the schemas'
    validators are pure, so running them here has no side effect. What a field
    carries outside its annotation does not run: a top-level ``Annotated``'s
    metadata, which Pydantic moves into ``field.metadata``, and model
    validators. Constraints live there too, and are excluded on purpose: a long
    text over its ``max_length`` is still text, and must never be sent to the
    repairs.

    Total: any exception, from building the adapter or from validating,
    answers ``False``, and the value then takes the JSON decode.
    """
    try:
        try:
            adapter = _TEXT_ADAPTERS.get(annotation)
        except TypeError:  # unhashable annotation: build it uncached
            adapter = TypeAdapter(annotation)
        else:
            if adapter is None:
                adapter = _TEXT_ADAPTERS[annotation] = TypeAdapter(annotation)
        adapter.validate_python(text)
        return True
    except Exception:
        return False


# The annotation of a position the schema does not describe.
_UNKNOWN = object()


def _decode_against(value: Any, annotation: Any, *, xml_text: bool = False) -> Any:
    """Decode the JSON-encoded strings in *value*, directed by *annotation*.

    A string at a position the schema does not describe (the annotation is
    unknown) is kept. A string the annotation does not accept as text is
    JSON-decoded (both repairs included) and the result is decoded against the
    same annotation; one that cannot be decoded stays as raw text.

    A string the annotation does accept as text is read in JSON context: it
    arrived inside JSON arguments. When it is, parsed whole with no repair,
    JSON ``null``, a JSON string, an object or an array, it is an encoded value:
    it is decoded and decoded again against the same annotation, so a
    ``"null"`` id is absent rather than the text ``null``, and an encoded
    envelope is not shown to the user as text. Anything else — a number, a
    bool, prose, or text that only a repair makes JSON — is kept as text
    (#1822): ``"[1] disk full"`` is a summary, not a list, and ``"42"`` a
    summary that happens to be a number.

    *xml_text* says the string is raw XML text rather than a JSON value (a
    leaked parameter's VALUE, :func:`_recover_leaked_parameter`): there is no
    JSON context, so a string the annotation accepts as text is kept verbatim.
    It applies to *value*'s own string only, never to what that decodes to.

    Dicts recurse per key against the model's field annotation (a key that is
    not a field is untouched), lists per item; anything else is unchanged.
    """
    if isinstance(value, str):
        if annotation is _UNKNOWN:
            return value
        if _accepts_text(annotation, value):
            if xml_text:
                return value
            ok, decoded = _decode_whole_json(value)
            if ok and (decoded is None or isinstance(decoded, (str, dict, list))):
                return _decode_against(decoded, annotation)
            return value
        ok, decoded = _decode_json_text(value)
        return _decode_against(decoded, annotation) if ok else value
    if isinstance(value, dict):
        model = None if annotation is _UNKNOWN else _model_in(annotation)
        if model is None:
            return value
        fields = model.model_fields
        return {
            k: _decode_against(v, fields[k].annotation if k in fields else _UNKNOWN)
            for k, v in value.items()
        }
    if isinstance(value, list):
        item = None if annotation is _UNKNOWN else _item_of(annotation)
        if item is None:
            return value
        return [_decode_against(v, item) for v in value]
    return value


def _parse_nested_json(obj, schema_model):
    """Decode the JSON-encoded strings in the arguments, directed by the schema.

    A string the schema accepts as text at its position is never repaired into
    JSON or read as a number (#1822): ``"[1] disk full"`` is a summary, not a
    list, and the two repairs would otherwise cut it to ``[1]``. The arguments
    are JSON, though, so a text position whose string is itself, parsed whole,
    JSON ``null``, a JSON string, an object or an array takes the decoded value
    (:func:`_decode_against`): a ``"null"`` id is absent, not the text
    ``null``.

    *obj* may be a string: the whole argument object encoded once more. It is
    decoded (repairs included) and then parsed as an object. Each top-level key
    is decoded against the response field's annotation, else against the
    state-update model's field of that name (a leaked sibling, lifted
    afterwards by :func:`_recover_leaked_parameter`), else left as is; but a ``state_updates`` or ``check_readings`` string is decoded only when it parses whole, at any depth, and every other one is left to :func:`_normalize_state_updates`.
    """
    if isinstance(obj, str):
        ok, decoded = _decode_json_text(obj)
        if ok:
            return _parse_nested_json(decoded, schema_model)
    if not isinstance(obj, dict):
        return obj
    fields = schema_model.model_fields
    state_model = _state_model_of(schema_model)
    state_fields = state_model.model_fields if state_model is not None else {}
    out = {}
    for k, v in obj.items():
        if k in ("state_updates", "check_readings") and isinstance(v, str):
            ok, decoded = _decode_whole_json(v)
            out[k] = _parse_nested_json({k: decoded}, schema_model)[k] if ok else v
        elif k in fields:
            out[k] = _decode_against(v, fields[k].annotation)
        elif k in state_fields:
            out[k] = _decode_against(v, state_fields[k].annotation)
        else:
            out[k] = v
    return out


def _fix_enum_violations(obj, schema_dict, root_defs=None, *, in_state=False):
    """Recursively fix enum violations in the response object.

    A value with a close match takes it. One with none takes the enum's first
    member, except inside ``state_updates`` (*in_state*), where it is left as
    sent: validation fails on it and the prune rung takes its entry or field,
    so the case never records a member the model did not send (#3021).
    """

    if not isinstance(obj, dict):
        return obj

    properties = schema_dict.get("properties", {})
    if root_defs is None:
        root_defs = schema_dict.get("$defs", {})
    local_defs = schema_dict.get("$defs", {})
    all_defs = {**local_defs, **root_defs}

    fixed_obj = {}
    for key, value in obj.items():
        if key not in properties:
            fixed_obj[key] = value
            continue

        prop_schema = properties[key]

        if "enum" in prop_schema and isinstance(value, str):
            valid_values = prop_schema["enum"]
            if value not in valid_values:
                closest_match = difflib.get_close_matches(
                    value, valid_values, n=1, cutoff=0.6
                )
                if closest_match:
                    corrected = closest_match[0]
                    logger.warning(
                        f"Auto-correcting hallucinated enum value "
                        f"(value_len={len(value)}) -> '{corrected}' for field '{key}'"
                    )
                    fixed_obj[key] = corrected
                else:
                    fallback = value if in_state else valid_values[0]
                    shown = (
                        "left for validation"
                        if in_state
                        else f"using fallback '{fallback}'"
                    )
                    logger.warning(
                        f"No close match for hallucinated enum "
                        f"(value_len={len(value)}), {shown} for field '{key}'"
                    )
                    fixed_obj[key] = fallback
            else:
                fixed_obj[key] = value

        elif isinstance(value, dict):
            nested_schema = None
            if "$ref" in prop_schema:
                ref_name = prop_schema["$ref"].split("/")[-1]
                nested_schema = all_defs.get(ref_name, {})
            elif "anyOf" in prop_schema:
                for option in prop_schema["anyOf"]:
                    if "$ref" in option:
                        ref_name = option["$ref"].split("/")[-1]
                        nested_schema = all_defs.get(ref_name, {})
                        break
                    elif option.get("type") != "null":
                        nested_schema = option
                        break
            elif "properties" in prop_schema:
                nested_schema = prop_schema

            if nested_schema:
                fixed_obj[key] = _fix_enum_violations(
                    value,
                    nested_schema,
                    root_defs,
                    in_state=in_state or key == "state_updates",
                )
            else:
                fixed_obj[key] = value

        elif isinstance(value, list):
            fixed_list = []
            item_schema = None
            if "items" in prop_schema:
                if "$ref" in prop_schema["items"]:
                    ref_name = prop_schema["items"]["$ref"].split("/")[-1]
                    item_schema = all_defs.get(ref_name, {})
                else:
                    item_schema = prop_schema["items"]
            elif "anyOf" in prop_schema:
                for option in prop_schema["anyOf"]:
                    if option.get("type") == "array" and "items" in option:
                        if "$ref" in option["items"]:
                            ref_name = option["items"]["$ref"].split("/")[-1]
                            item_schema = all_defs.get(ref_name, {})
                        else:
                            item_schema = option["items"]
                        break

            for item in value:
                if isinstance(item, dict) and item_schema:
                    fixed_list.append(
                        _fix_enum_violations(
                            item, item_schema, root_defs, in_state=in_state
                        )
                    )
                else:
                    fixed_list.append(item)
            fixed_obj[key] = fixed_list

        else:
            fixed_obj[key] = value

    return fixed_obj
