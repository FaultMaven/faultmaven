"""The standalone import of the runbook files under data/knowledge/: each one
not already a live draft or a published runbook becomes a draft row holding
its text.

An import, never a reconciliation (#1950). A draft's text is its row's
``content`` column, so what is or is not on this process's disk decides
nothing about any draft; the service refuses the scan outright under
``TENANT_PROVIDER=multi``, where replicas share no disk.

The scan runs only where there are no teams (single-tenant builds no team
service), so a ``team_*`` directory names no team a draft could be shared with.
Its files are imported as ``personal`` and the result's ``notes`` say so, file
by file (#1986): a ``team`` scope with no team behind it would publish a row
that is labelled team-visible and is seen by its owner alone."""

import logging
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import and_, select

from faultmaven.exceptions import (
    ConflictError,
)
from faultmaven.infrastructure.persistence.models import (
    ConversionDraftModel,
    KnowledgeItemModel,
)
from faultmaven.modules.knowledge.contracts import is_global_authoring_allowed
from faultmaven.modules.knowledge.domain.models.conversion import (
    AnalysisResult,
    ConversionDraft,
    ConversionStatus,
    DraftStatus,
    SourceAssessment,
    SourceFileInfo,
    generate_conversion_id,
    generate_draft_id,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.draft_retirement import (
    discard_drafts,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.job_persistence import (
    _persist_job,
)
from faultmaven.modules.knowledge.domain.services.runbook_gate import (
    avalidate_and_score,
)
from faultmaven.modules.knowledge.draft_content import DRAFT_CONTENT_MAX_CHARS
from faultmaven.modules.knowledge.exceptions import (
    GateRefused,
)
from faultmaven.modules.knowledge.taxonomy import RunbookSeverity, member_value
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.frontmatter import load_frontmatter_yaml, match_frontmatter
from faultmaven.utils.runbook_id import (
    RunbookPathEscape,
    resolve_runbook_path,
)

logger = logging.getLogger(__name__)


QUALITY_WARNING_THRESHOLD = 50.0

# A draft's ``quality_warning`` below the threshold, one text per writer. The
# read (``get_conversion``) gives the same text, chosen by the job's stored
# analysis, so a reopened conversion warns as its first answer did (#2451).
#: A model conversion's draft, from a document or a case.
CONVERSION_QUALITY_WARNING = (
    "Quality score is below 50. The source material may lack sufficient "
    "diagnostic commands, resolution steps, or verification procedures. "
    "Manual editing is recommended before verification."
)
#: The manual template's draft (``create_runbook_from_template``).
TEMPLATE_QUALITY_WARNING = (
    "Quality score is below 50. Consider adding more detailed "
    "diagnostic commands, resolution steps, or verification procedures."
)
#: A scanned file's draft (this module).
SCAN_QUALITY_WARNING = "Quality score is below 50. Review and edit before verifying."


async def _scan_for_runbooks_impl(
    data_dir,
    db_session_factory,
    share_repo,
    user_id: str,
    enterprise_id: Optional[str] = None,
    is_platform_admin: bool = False,
    *,
    sanitizer,
) -> dict:
    # Whether this caller may mint global-scope drafts. Computed once (the
    # policy is per-caller, not per-file); global-inferred files are skipped
    # below when this is False.
    global_authoring_allowed = is_global_authoring_allowed(is_platform_admin)

    discovered = []
    skipped = 0
    errors = []
    # What the caller should know about files that WERE imported, as opposed to
    # ``errors``, which names files that were not.
    notes: list[str] = []

    from faultmaven.utils.runbook_id import item_id_from_runbook_id

    # The runbook ids live drafts already hold. A walked file whose id is here
    # is SKIPPED: it is already a draft, and its row — not the file — is that
    # draft's text from then on.
    live_runbook_ids: set[str] = set()
    # item_ids already published into knowledge_items — e.g. by the
    # startup KB bootstrap, which ingests shipped runbooks DIRECTLY
    # (bypassing conversion_drafts entirely, per kb_init's design). Such
    # files have no draft row, so without this set the disk walk below
    # would treat them as "untracked" and manufacture a phantom draft for
    # every already-published runbook.
    ingested_item_ids: set[str] = set()
    if db_session_factory:
        async with db_session_factory() as session:
            ingested_result = await session.execute(select(KnowledgeItemModel.item_id))
            ingested_item_ids = set(ingested_result.scalars().all())

            all_drafts_result = await session.execute(select(ConversionDraftModel))
            all_draft_models = all_drafts_result.scalars().all()

            # Database-only clean-up: drafts the database itself shows are
            # redundant. Nothing here looks at the disk.
            discarded: list[str] = []

            for draft_model in all_draft_models:
                if draft_model.status == DraftStatus.DISCARDED.value:
                    continue

                # If this draft has already been activated (has a
                # knowledge_item_id linking it to a KB entry), it's a
                # verified draft that should not be shown as pending.
                # Do NOT delete drafts based on title matching against
                # ChromaDB — stale data from previous sessions causes
                # false positives that remove un-activated drafts.
                if draft_model.status == "draft" and getattr(
                    draft_model, "knowledge_item_id", None
                ):
                    discarded.append(draft_model.id)
                    logger.info(
                        f"Removed duplicate draft {draft_model.id} "
                        f"(already has knowledge_item_id)"
                    )
                    continue

                # Redundant phantom draft: this runbook is already
                # published in knowledge_items (typically by the startup
                # bootstrap, which never sets knowledge_item_id on a
                # draft because it bypasses the drafts table). Discard so
                # it stops showing as pending in the Drafts tab.
                if (
                    draft_model.status == "draft"
                    and draft_model.runbook_id
                    and item_id_from_runbook_id(draft_model.runbook_id)
                    in ingested_item_ids
                ):
                    discarded.append(draft_model.id)
                    logger.info(
                        f"Discarded phantom draft {draft_model.id} "
                        f"(its runbook is already published in knowledge_items)"
                    )
                    continue

                if draft_model.status == "verified" and not getattr(
                    draft_model, "knowledge_item_id", None
                ):
                    # A legacy half-state row: verify_draft commits VERIFIED
                    # only after successful ingestion, and the two deleters
                    # (delete_document, fm-reset-kb) retire a draft before
                    # deleting its item (#2369), so this is an older row, or
                    # one whose item another path deleted (the key's SET
                    # NULL; the schema guard is #2385). Warn loudly rather
                    # than silently downgrading — a silent revert is what
                    # corrupted live data in the incident this path was
                    # rewritten to prevent.
                    logger.warning(
                        f"Draft {draft_model.id} has status=verified "
                        f"but no knowledge_item_id (legacy half-state). "
                        f"Leaving as-is; investigate and clean up via "
                        f"explicit admin action if needed."
                    )

                live_runbook_ids.add(draft_model.runbook_id)

            # Release the live-conversion claim of any case job whose last
            # live draft this sweep discarded — same transaction, same rule
            # as the explicit discard paths: a held unique slot on
            # conversion_jobs.live_case_id with no live draft behind it
            # would block that case's regeneration forever.
            #
            # A draft verified while this waited for its job is left alone.
            if discarded:
                still = ConversionDraftModel.status == DraftStatus.DRAFT.value
                await discard_drafts(
                    session, and_(ConversionDraftModel.id.in_(discarded), still)
                )

            await session.commit()

    # Walk all scope directories
    knowledge_dir = data_dir
    if not knowledge_dir.exists():
        return {
            "discovered": 0,
            "skipped": 0,
            "errors": [],
            "notes": [],
            "drafts": [],
        }

    for position, md_file in enumerate(sorted(knowledge_dir.rglob("*.md")), start=1):
        # A log line never holds the name. The caller gets it in ``errors`` for a
        # file that cannot be imported, never for one the walk passes over.
        log_name = f"file {position} of the walk (name_len={len(md_file.name)})"

        # Skip a ``sources`` directory: what it would hold is source uploads,
        # not runbooks. Nothing writes one (sources are not retained,
        # document-to-runbook-conversion.md §9.4); the skip only keeps such a
        # directory, if one is placed in the tree, out of the walk.
        if "sources" in md_file.parts:
            continue

        # The walk starts inside the tree, but ``rglob`` follows symlinks:
        # a link planted at ``data/knowledge/global/innocent.md`` pointing
        # at ``/etc/anything`` is yielded here, and before this check it was
        # read and minted into a draft row — the exact shape every other
        # path in this service refuses. Both halves of the module must agree
        # on whether a file is a runbook, so the walk asks the same guard
        # (#1213 follow-up).
        try:
            resolve_runbook_path(
                md_file,
                source=f"scanned file ({md_file.name})",
                root=knowledge_dir,
            )
        except RunbookPathEscape as exc:
            logger.warning(
                "skipping a scanned file outside the tree: %s (%s)",
                log_name,
                exception_log_name(exc),
            )
            errors.append(f"{md_file.name}: outside the knowledge folder")
            skipped += 1
            continue

        # Read and validate
        try:
            content = md_file.read_text(encoding="utf-8")
        except Exception as e:
            # The caller gets the file's NAME and the exception's CLASS, never
            # its text (#836): an ``OSError`` names the file's server path.
            logger.warning("scan cannot read %s: %s", log_name, exception_log_name(e))
            errors.append(f"{md_file.name}: cannot read ({type(e).__name__})")
            continue

        if len(content.strip()) < 100:
            errors.append(f"{md_file.name}: too short ({len(content)} chars)")
            continue
        # The edit bound, so no draft is born that cannot be edited (#1950).
        if len(content) > DRAFT_CONTENT_MAX_CHARS:
            errors.append(
                f"{md_file.name}: too long ({len(content)} chars; a draft holds "
                f"at most {DRAFT_CONTENT_MAX_CHARS})"
            )
            continue

        # Extract metadata from frontmatter
        fm_match = match_frontmatter(content)
        metadata = {}
        if fm_match:
            try:
                metadata = load_frontmatter_yaml(fm_match.group(1)) or {}
            except Exception:
                pass

        title = metadata.get("title", md_file.stem.replace("-", " ").title())
        runbook_id = metadata.get("id", md_file.stem)

        # Skip files already published into knowledge_items (e.g. by the
        # startup bootstrap, which ingests directly and never creates a
        # draft). Without this the scan manufactures a phantom draft for
        # every already-published runbook.
        if item_id_from_runbook_id(runbook_id) in ingested_item_ids:
            skipped += 1
            continue

        # Already a live draft — imported by an earlier scan, or made any other
        # way — or met earlier in this walk. Concurrent scans are serialized by
        # ``_scan_lock``.
        if runbook_id in live_runbook_ids:
            skipped += 1
            continue

        # Infer scope from directory path
        scope = "global"
        relative = md_file.relative_to(knowledge_dir)
        scope_dir_name = relative.parts[0] if len(relative.parts) > 1 else ""
        imported_as_personal_note: Optional[str] = None
        if scope_dir_name.startswith("personal_") or scope_dir_name.startswith("user_"):
            scope = "personal"
        elif scope_dir_name.startswith("team_"):
            # A team's visibility is a share row tied to a real team (ADR-013
            # §D4), and a directory name is not one. This scan runs only on a
            # single-tenant deployment, which has no teams, so there is no team
            # to share the draft with: the file is what it can be, a personal
            # runbook, and the caller is told below (#1986). Minting
            # ``scope="team"`` with ``team_id=None`` published a row labelled
            # team that no team could see.
            scope = "personal"
            imported_as_personal_note = (
                f"{relative.as_posix()} imported as personal: this deployment "
                f"has no teams to share it with"
            )

        # Global-tier authoring gate: a global-inferred file mints a draft
        # into the platform corpus (verified → readable by every tenant,
        # retrieved for every tenant). A caller who may not author global scope (any
        # tenant session under multi, or a non-admin single-tenant) skips it
        # rather than minting an ungated global draft; the personal files
        # discovered in the same scan (a ``team_*`` directory's among them)
        # still proceed (#770, R4).
        if scope == "global" and not global_authoring_allowed:
            logger.info(
                "Scan skipped global-scope %s: caller not permitted to "
                "author global (platform corpus) knowledge",
                log_name,
            )
            skipped += 1
            continue

        # In a worker, validating ONCE (#1417, #2661). A refusal for this
        # file's input alone is this file's error. A check that is busy or
        # could not run stops the scan (503), and one that raises stops it
        # with the 500, the files before it imported.
        try:
            validation, quality = await avalidate_and_score(content, principal=user_id)
        except GateRefused as refused:
            errors.append(f"{md_file.name}: {refused}")
            continue

        draft_id = generate_draft_id()
        quality_warning = None
        if quality.overall < QUALITY_WARNING_THRESHOLD:
            quality_warning = SCAN_QUALITY_WARNING

        # No scrub here, on purpose (#1981): nothing is derived from the title
        # before `_persist_job` (the draft's id is the file's own `id`), so the
        # persistence choke IS this path's entry. It redacts the title, cuts it
        # to the column and assigns it back to the draft, and `discovered`
        # below reads the draft, so the response, the row and the listing are
        # one text. A scan that cannot redact stops there (503), with the files
        # before this one already imported.
        title = title if isinstance(title, str) else str(title)

        draft = ConversionDraft(
            draft_id=draft_id,
            runbook_id=runbook_id,
            title=title,
            scope=scope,
            status=DraftStatus.DRAFT,
            validation=validation,
            quality_score=quality,
            content_preview=content[:500],
            content=content,
            quality_warning=quality_warning,
        )

        # Extract metadata from frontmatter for dashboard filters
        from faultmaven.utils.frontmatter import extract_frontmatter_metadata

        fm_meta = extract_frontmatter_metadata(content)
        raw_tags = metadata.get("tags", [])
        # ConversionDraftModel.tags is a TagsArray TypeDecorator that
        # expects a list[str] — the decorator handles cross-dialect
        # serialization (TEXT[] on PG, comma-joined TEXT on SQLite).
        # Don't pre-join; pass the list shape directly.
        if isinstance(raw_tags, list):
            tags_list: Optional[List[str]] = [str(t) for t in raw_tags] or None
        elif raw_tags:
            tags_list = [str(raw_tags)]
        else:
            tags_list = None

        # Persist as a synthetic conversion job.
        #
        # A ``ConflictError`` here means a live draft in this tenant took this
        # file's ``runbook_id`` after the walk read ``live_runbook_ids`` — a
        # draft another request committed meanwhile. The scan SKIPS what it
        # cannot take, the way it does for a path it cannot contain: one
        # unmintable file must not abort the walk over the rest, and the
        # operator needs the filename to fix it.
        conversion_id = generate_conversion_id()
        try:
            await _persist_job(
                db_session_factory,
                share_repo,
                conversion_id=conversion_id,
                user_id=user_id,
                enterprise_id=enterprise_id,
                scope=scope,
                team_id=None,
                status=ConversionStatus.COMPLETED,
                source_file=SourceFileInfo(
                    filename=md_file.name,
                    size_bytes=md_file.stat().st_size,
                    content_type="text/markdown",
                ),
                analysis=AnalysisResult(
                    is_actionable=True,
                    failure_modes=[],
                    source_assessment=SourceAssessment(
                        content_type="file_scan",
                        actionability_rating="unknown",
                        missing_information=[],
                    ),
                ),
                drafts=[draft],
                created_at=datetime.now(timezone.utc),
                sanitizer=sanitizer,
            )
        except ConflictError as exc:
            logger.warning(
                "skipping a scanned runbook whose id is already taken: %s, "
                "scope=%s (%s)",
                log_name,
                scope,
                exception_log_name(exc),
            )
            errors.append(
                f"{md_file.name}: runbook id {runbook_id!r} is already held "
                f"by another live draft in this enterprise"
            )
            continue

        # Set metadata columns on the draft record
        if db_session_factory:
            async with db_session_factory() as session:
                result = await session.execute(
                    select(ConversionDraftModel).where(
                        ConversionDraftModel.id == draft_id
                    )
                )
                dm = result.scalar_one_or_none()
                if dm:
                    dm.domain = fm_meta.get("domain")
                    dm.service = fm_meta.get("service")
                    # The scan records files whatever their validation verdict,
                    # so this value is unvalidated, and the column's CHECK
                    # admits only the vocabulary: one file with an
                    # off-vocabulary severity used to abort the whole scan.
                    # The draft carries the validation error; the column
                    # records nothing until the file is fixed (#1886).
                    dm.severity = member_value(RunbookSeverity, fm_meta.get("severity"))
                    dm.tags = tags_list
                    dm.document_type = "runbook"
                    await session.commit()

        live_runbook_ids.add(runbook_id)
        if imported_as_personal_note:
            notes.append(imported_as_personal_note)
        discovered.append(
            {
                "conversion_id": conversion_id,
                "draft_id": draft_id,
                "title": draft.title,
                "runbook_id": runbook_id,
                "scope": scope,
                "validation_passed": validation.passed,
                "quality_score": quality.overall,
            }
        )

    return {
        "discovered": len(discovered),
        "skipped": skipped,
        "errors": errors,
        "notes": notes,
        "drafts": discovered,
    }
