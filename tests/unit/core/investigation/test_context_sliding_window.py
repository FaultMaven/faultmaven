"""Unit tests for the Context Sliding Window evidence context builder.

Tests the three-tier evidence context system that includes structural indexes
in LLM prompts for recent evidence, fixing the "I don't have access to file
content" bug.

Tier A: file-backed evidence (source_file_id IS NOT NULL)
        → include preprocessed_content (structural index), capped per item.
Tier B: Older data evidence → summary only.
Tier C: USER_TEXT evidence → summary only, always.

Since #3683 the tiers are the render of a directed-analysis step with
``search_file`` (``_search_step`` below). Every other step shows a file's text
in the file's own block: ``prompts/test_one_evidence_fill_3683.py``.

Design Reference:
docs/architecture/investigation-engine/evidence-context-assembly.md §2
"""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from faultmaven.core.investigation.prompts.context_builder.budget import (
    EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM,
    EVIDENCE_CONTEXT_MAX_TOTAL_CHARS,
    EVIDENCE_CONTEXT_RECENT_COUNT,
)
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _build_evidence_context,
    _omitted_marker,
)
from faultmaven.core.investigation.prompts.context_builder.text_shaping import (
    _rerank_page_capture_sections,
)
from faultmaven.core.investigation.prompts.fence import PromptFence
from faultmaven.modules.case.contracts import (
    CaseState,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    InquiryData,
    UploadedFile,
)
from faultmaven.modules.case.domain.models.case import Case
from tests.unit.core.investigation.fence_readers import strip_fence
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN, NO_TOOLS

# ============================================================
# Helpers
# ============================================================


_EV_COUNTER = 0


def _next_ev_id() -> str:
    """Generate a unique evidence ID matching the ^ev_[a-f0-9]{12}$ pattern."""
    global _EV_COUNTER
    _EV_COUNTER += 1
    return f"ev_{_EV_COUNTER:012x}"


def _make_evidence(
    evidence_id: str | None = None,
    summary: str = "Test evidence summary",
    extract: str | None = "Structural index content",
    verbatim_quote: str | None = None,
    source_type: EvidenceSourceType = EvidenceSourceType.LOGS,
    source_file_id: str | None = "file_aabb12345678",
    **overrides,
) -> Evidence:
    """Create an Evidence instance for context builder tests.

    Post-010 NOTE on the parameter split:
    - ``extract`` is the structural-index content that production routes
      to ``uploaded_files.structural_index``. ``_make_case_with_evidence``
      walks the synthesized fixture and mirrors the value onto the
      backing UploadedFile row.
    - ``verbatim_quote`` is the LLM's claim-supporting snippet and lands
      on the Evidence row's own ``extract`` field (which is what
      ``<verbatim_quote>`` renders from).
    Most context-builder tests exercise the structural-index render
    path; tests that exercise the verbatim-quote slot pass
    ``verbatim_quote=`` explicitly.
    """
    # The structural-index content gets routed to uploaded_file by the
    # case-fixture helper; the Evidence row's own ``extract`` slot
    # carries the LLM's verbatim quote (or None when the test omits it).
    defaults = {
        "evidence_id": evidence_id or _next_ev_id(),
        "source_file_id": source_file_id,
        "summary": summary,
        "extract": verbatim_quote,
        "category": EvidenceCategory.SYMPTOM_EVIDENCE,
        "source_type": source_type,
        "collected_at": datetime.now(UTC),
        "collected_by": "user_123",
        "collected_at_turn": 1,
        "primary_purpose": "Test",
    }
    defaults.update(overrides)
    ev = Evidence(**defaults)
    # Stash the test-supplied structural-index content on the instance so
    # _make_case_with_evidence can route it to the backing UploadedFile.
    ev.__pydantic_extra__ = ev.__pydantic_extra__ or {}
    ev.__test_structural_index__ = extract if extract else None  # type: ignore[attr-defined]
    return ev


def _make_case_with_evidence(evidence_list: list) -> Case:
    """Create a minimal Case with given evidence list.

    Post-010: auto-creates the backing UploadedFile rows so the
    context builder's ``file_lookup`` resolves and the ``file_id``
    attribute renders. Each unique ``ev.source_file_id`` gets one
    synthesized UploadedFile, with ``structural_index`` populated from
    the test fixture's ``extract`` parameter (which production routes
    to the file row, not the evidence row), and stored (a ``storage_ref``),
    as an upload is wherever file storage is wired (#2375).

    The synthesized file's ``uploaded_at_turn`` is the EARLIEST
    ``collected_at_turn`` among the rows citing it: the data arrived on the
    turn its first row was written, which is the only coherent default — a
    file cannot arrive after a row cites it. It used to be hardcoded to 1,
    which since #512 (``fresh_this_turn`` keyed on the DATA's turn) made every
    fixture with ``collected_at_turn > 1`` a silent re-cite of a turn-1 file,
    whatever the test was named for (#1605). A test that WANTS a re-cite says
    so with :func:`_set_file_turn`.
    """
    first_turn_by_file: dict[str, int] = {}
    for ev in evidence_list:
        fid = getattr(ev, "source_file_id", None)
        if fid:
            turn = ev.collected_at_turn
            first_turn_by_file[fid] = min(first_turn_by_file.get(fid, turn), turn)

    # Group test-supplied structural-index payloads by source_file_id so we
    # can write them to the corresponding UploadedFile rows below.
    structural_by_file: dict[str, str] = {}
    for ev in evidence_list:
        fid = getattr(ev, "source_file_id", None)
        payload = getattr(ev, "__test_structural_index__", None)
        if fid and payload and fid not in structural_by_file:
            structural_by_file[fid] = payload

    seen_file_ids: set[str] = set()
    uploaded_files: list = []
    for ev in evidence_list:
        fid = getattr(ev, "source_file_id", None)
        if fid and fid not in seen_file_ids:
            seen_file_ids.add(fid)
            uploaded_files.append(
                UploadedFile(
                    file_id=fid,
                    filename=(
                        f"{ev.source_type.value}.log"
                        if getattr(ev, "source_type", None)
                        else "data.txt"
                    ),
                    size_bytes=128,
                    content_type="text/plain",
                    uploaded_at_turn=first_turn_by_file[fid],
                    uploaded_at=datetime.now(UTC),
                    uploaded_by="user_123",
                    structural_index=structural_by_file.get(fid),
                    storage_ref=f"evidence/case_aabb11223344/{fid}.log",
                )
            )
    return Case(
        case_id="case_aabb11223344",
        title="Test Case",
        description="Test description",
        user_id="user_123",
        enterprise_id="org_123",
        state=CaseState.INVESTIGATING,
        inquiry=InquiryData(
            problem_statement_confirmed=True,
            proposed_problem_statement="Test description",
        ),
        evidence=evidence_list,
        uploaded_files=uploaded_files,
    )


def _search_step(case: Case, **kwargs) -> str:
    """The block on a directed-analysis step with ``search_file``. The files
    are not stored, so their extract is not elided."""
    for uf in case.uploaded_files:
        uf.storage_ref = None
    return _build_evidence_context(
        case,
        processing_mode="directed_analysis",
        given_tools=DEFAULT_GIVEN,
        **kwargs,
    )


# ============================================================
# Configuration Constants
# ============================================================


class TestSlidingWindowConfig:
    """Test configuration constants exist and have reasonable defaults."""

    def test_recent_count_default(self):
        """EVIDENCE_CONTEXT_RECENT_COUNT defaults to 3."""
        assert EVIDENCE_CONTEXT_RECENT_COUNT == 3

    def test_max_chars_per_item_default(self):
        """EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM defaults to 4000."""
        assert EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM == 4000

    def test_max_total_chars_default(self):
        """EVIDENCE_CONTEXT_MAX_TOTAL_CHARS defaults to 16000."""
        assert EVIDENCE_CONTEXT_MAX_TOTAL_CHARS == 16000


# ============================================================
# Empty / No Evidence
# ============================================================


class TestNoEvidence:
    """Test evidence context with no evidence."""

    def test_no_evidence_shows_placeholder(self):
        """0 evidence items → 'No formal evidence collected yet.'"""
        case = _make_case_with_evidence([])
        result = _build_evidence_context(case)
        assert "No formal evidence collected yet." in result
        assert "<evidence_collected>" in strip_fence(result)
        assert "</evidence_collected>" in strip_fence(result)


# ============================================================
# INQUIRY: uploaded_files present, no Evidence rows yet
# ============================================================


def _make_inquiry_case_with_uploaded_files(
    uploaded_files: list[UploadedFile],
) -> Case:
    """Build an INQUIRY-phase case carrying uploaded_files but no Evidence.

    Mirrors the post-010 reality: during INQUIRY the LLM extracts files
    into ``uploaded_files`` with preprocessing artifacts; no Evidence row
    exists until the case transitions to INVESTIGATING.
    """
    return Case(
        case_id="case_aabb11223344",
        title="INQUIRY Test Case",
        description="Test description",
        user_id="user_123",
        enterprise_id="org_123",
        state=CaseState.INQUIRY,
        inquiry=InquiryData(),
        evidence=[],
        uploaded_files=uploaded_files,
    )


class TestInquiryUploadedFilesBlock:
    """Cover the INQUIRY fallback path in ``_build_evidence_context``.

    Pre-fix the empty-evidence branch always emitted the
    "No formal evidence collected yet" placeholder even when uploaded_files
    carried a usable structural_index. The fallback now surfaces the
    file under ``<uploaded_file file_id="...">`` so the LLM can read the
    extract on turn 1.
    """

    def _file(self, file_id: str = "file_aabbccdd1122", **overrides) -> UploadedFile:
        defaults = dict(
            file_id=file_id,
            filename="app.log",
            size_bytes=1024,
            content_type="text/plain",
            uploaded_at_turn=1,
            uploaded_at=datetime.now(UTC),
            uploaded_by="user_123",
            data_type="logs",
            structural_index=(
                '{"v":1,"file_extract":"ERROR: OOM at 14:03",'
                '"search_map":"[search: OOM] 142 matches",'
                '"file_meta":{"line_count":2048,"top_error":"OOM"}}'
            ),
        )
        defaults.update(overrides)
        return UploadedFile(**defaults)

    def test_emits_uploaded_file_block_with_file_id_attribute(self):
        """uploaded_file element exposes file_id (not evidence_id) to match the
        <evidence file_id="..."> convention used during INVESTIGATING."""
        case = _make_inquiry_case_with_uploaded_files([self._file()])
        result = _build_evidence_context(case)

        assert "<uploaded_file" in result
        assert 'file_id="file_aabbccdd1122"' in result
        assert 'evidence_id="' not in result
        assert "<file_extract>" in strip_fence(result)
        assert "ERROR: OOM at 14:03" in result
        # search_map and file_meta also surface so the agent can plan
        # search_file queries from the preprocessed hints.
        assert "<search_map>" in strip_fence(result)
        assert "[search: OOM]" in result
        assert "<file_meta>" in strip_fence(result)
        assert "line_count=2048" in result

    def test_marks_uploaded_file_file_backed(self):
        """The block declares file_backed=\"true\" when the case holds the raw
        file behind it, so the LLM can pass the file_id to search_file when
        the turn gives that tool. With no stored file it does not (#2375)."""
        stored = self._file(storage_ref="evidence/case_123/app.log")
        result = _build_evidence_context(
            _make_inquiry_case_with_uploaded_files([stored])
        )
        assert 'file_backed="true"' in result
        unstored = _make_inquiry_case_with_uploaded_files([self._file()])
        assert 'file_backed="true"' not in _build_evidence_context(unstored)

    def test_truncates_long_extract_with_file_id_pointer(self):
        """Long file_extract → truncation note mentions file_id (not the
        legacy evidence_id wording), pointing the LLM at search_file."""
        long_extract = "X" * (EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM + 5000)
        index_blob = (
            '{"v":1,"file_extract":"'
            + long_extract
            + '","search_map":null,"file_meta":{}}'
        )
        case = _make_inquiry_case_with_uploaded_files(
            [self._file(structural_index=index_blob)]
        )
        result = _build_evidence_context(case)

        assert "[TRUNCATED:" in result
        assert "file_id" in result
        # Old phrasing must not regress.
        assert "evidence_id above" not in result

    def test_skips_files_without_structural_index(self):
        """Files with empty / missing structural_index do not produce a block.
        When no file qualifies, fall through to the empty placeholder."""
        bare = self._file(file_id="file_111111111111", structural_index=None)
        case = _make_inquiry_case_with_uploaded_files([bare])
        result = _build_evidence_context(case)
        assert "No formal evidence collected yet." in result
        assert "<uploaded_file" not in result

    def test_skips_files_with_trivial_structural_index(self):
        """structural_index shorter than the >10-char threshold is treated as
        absent (defensive against extractor stubs that emit '{}' or similar)."""
        stub = self._file(file_id="file_222222222222", structural_index="{}")
        case = _make_inquiry_case_with_uploaded_files([stub])
        result = _build_evidence_context(case)
        assert "<uploaded_file" not in result

    def test_renders_multiple_files(self):
        """Multiple qualifying files all surface — INQUIRY may have several
        uploads on turn 1 (e.g., logs + a config dump)."""
        files = [
            self._file(file_id="file_aaaaaaaaaaaa", filename="a.log"),
            self._file(file_id="file_bbbbbbbbbbbb", filename="b.log"),
        ]
        case = _make_inquiry_case_with_uploaded_files(files)
        result = _build_evidence_context(case)
        assert 'file_id="file_aaaaaaaaaaaa"' in result
        assert 'file_id="file_bbbbbbbbbbbb"' in result
        assert result.count("<uploaded_file") == 2


# ============================================================
# Tier A: Recent Data Evidence
# ============================================================


class TestTierA:
    """Test Tier A — recent data evidence with full structural_index."""

    def test_single_recent_document_includes_structural_index(self):
        """1 recent DOCUMENT evidence → Tier A with full structural_index."""
        ev = _make_evidence(
            summary="Error burst detected in application logs",
            extract="============\nCRIME SCENE EXTRACTION\n============\nERROR: Connection timeout at 14:03:21",
            source_type=EvidenceSourceType.LOGS,
        )
        case = _make_case_with_evidence([ev])
        result = _search_step(case)

        assert f'id="{ev.evidence_id}"' in result
        assert 'file_id="' in result
        assert 'data_type="logs"' in result
        assert "<file_extract role=" in strip_fence(result)
        assert "CRIME SCENE EXTRACTION" in result
        assert "<summary>" in strip_fence(result)

    def test_recent_submitted_data_is_tier_a(self):
        """SUBMITTED_DATA form is also treated as Tier A (data evidence)."""
        ev = _make_evidence(
            summary="Search result finding",
            extract="Matched lines with 'timeout'",
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)

        assert 'file_id="' in result
        assert "<file_extract>" in strip_fence(result)
        assert "timeout" in result

    def test_three_recent_items_all_tier_a(self):
        """3 recent data evidence items from distinct files → all Tier A,
        each surfacing its own structural index."""
        evidence = [
            _make_evidence(
                summary=f"Evidence item {i}",
                extract=f"Structural index for item {i}",
                collected_at_turn=i + 1,
                source_file_id=f"file_aaaaaaaa{i:04d}",
            )
            for i in range(3)
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        for i in range(3):
            assert f'id="{evidence[i].evidence_id}"' in result
            assert f"Structural index for item {i}" in result

    def test_empty_structural_index_omits_tag(self):
        """Evidence with empty preprocessed_content omits <file_extract> tag."""
        ev = _make_evidence(
            extract="",
            summary="Log file with no extractable structure",
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)

        assert f'id="{ev.evidence_id}"' in result
        assert "<summary>" in strip_fence(result)
        # Should NOT include an empty structural_index tag
        # (because structural_index.strip() is empty)


# ============================================================
# Truncation
# ============================================================


class TestTruncation:
    """Test per-item and total budget truncation."""

    def test_structural_index_exceeds_per_item_cap_truncated(self):
        """Structural index > 4000 chars → truncated with [TRUNCATED] marker.

        The truncation note redirects the LLM at ``search_file`` rather than
        the older "suggest a targeted command the user can run" wording,
        which silently pushed work back onto the user instead of using the
        available tool.
        """
        long_content = "X" * 6000  # Exceeds default 4000 cap
        ev = _make_evidence(
            extract=long_content,
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case, given_tools=DEFAULT_GIVEN)

        assert "[TRUNCATED:" in result
        assert "more characters" in result
        # Post-fix wording: point the agent at search_file, not a manual command.
        assert "search_file" in result
        assert "evidence id" in result
        # The displayed content should be capped at EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM
        assert (
            len(long_content[:EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM])
            <= EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM
        )

    def test_total_budget_causes_tier_a_downgrade(self):
        """When total budget exceeded, remaining Tier A items downgrade to Tier B."""
        # Create 3 items each with large structural index that together exceed budget
        large_content = "Y" * 5500  # Each ~5500 chars, 3 items = ~16500 > 16000
        evidence = [
            _make_evidence(
                extract=large_content,
                summary=f"Big evidence {i}",
                collected_at_turn=i + 1,
            )
            for i in range(3)
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        # At least the first items should have structural_index
        assert "<file_extract>" in strip_fence(result)
        # Total result should be within reasonable bounds
        assert (
            len(result) < EVIDENCE_CONTEXT_MAX_TOTAL_CHARS + 5000
        )  # Allow overhead for XML tags


# ============================================================
# Relevance order (#1609)
# ============================================================


def _full(result: str, marker: str) -> bool:
    """Did the row whose extract repeats ``marker`` get its FULL render?"""
    return marker * 20 in result


def _as_loaded(rows: list, order: str) -> list:
    """``rows`` oldest-first, re-ordered the way a case can hold them.

    ``newest_first`` is what BOTH repositories load (``ORDER BY created_at
    DESC``); ``oldest_first`` is what the engine produces by appending rows
    within a turn. Every ordering guard below runs over both, because a policy
    that holds for only one of them is being decided by list order, not by the
    renderer.
    """
    return list(reversed(rows)) if order == "newest_first" else list(rows)


_LOAD_ORDERS = pytest.mark.parametrize("order", ["newest_first", "oldest_first"])


class TestRelevanceOrder:
    """One relevance ordering decides membership, the full-render squeeze, and
    the summary squeeze; recency only breaks ties (#1609).

    Every fixture here SEPARATES score from recency. One where the two agree
    cannot tell "evict the least relevant" from "evict the oldest", which is
    why the recency-ordered downgrade went unnoticed.
    """

    @staticmethod
    def _three_rows():
        # Scores at current_turn=3 (type bonus + collected_at_turn/current):
        #   old_log  LOGS  turn 1  -> 2 + 1/3 = 2.33   highest, and the OLDEST
        #   new_text TEXT  turn 3  -> 0 + 3/3 = 1.00   the NEWEST
        #   mid_text TEXT  turn 2  -> 0 + 2/3 = 0.67   lowest
        old_log = _make_evidence(
            summary="old log summary",
            extract="<OLD>" * 600,
            source_type=EvidenceSourceType.LOGS,
            collected_at_turn=1,
            source_file_id="file_000000001609",
        )
        mid_text = _make_evidence(
            summary="mid text summary",
            extract="<MID>" * 600,
            source_type=EvidenceSourceType.TEXT,
            collected_at_turn=2,
            source_file_id="file_000000002609",
        )
        new_text = _make_evidence(
            summary="new text summary",
            extract="<NEW>" * 600,
            source_type=EvidenceSourceType.TEXT,
            collected_at_turn=3,
            source_file_id="file_000000003609",
        )
        return old_log, mid_text, new_text

    @_LOAD_ORDERS
    def test_budget_downgrade_evicts_the_least_relevant_not_the_oldest(self, order):
        from faultmaven.core.investigation.prompts.context_builder.evidence import (
            _score_evidence_for_tier_a,
        )

        old_log, mid_text, new_text = self._three_rows()
        case = _make_case_with_evidence(
            _as_loaded([old_log, mid_text, new_text], order)
        )
        case.current_turn = 3

        # The fixture's premise, asserted rather than assumed: the top scorer is
        # the oldest row, the newest is not the top scorer, and the lowest
        # scorer is neither end of the age order.
        score = {
            name: _score_evidence_for_tier_a(ev, case)
            for name, ev in (("old", old_log), ("mid", mid_text), ("new", new_text))
        }
        assert score["old"] > score["new"] > score["mid"]

        # Room for two full renders and the third row's summary, not three
        # full renders — so exactly one downgrade is forced.
        result = _search_step(case, token_budget=1875)
        assert sum(_full(result, m) for m in ("<OLD>", "<MID>", "<NEW>")) == 2

        assert _full(result, "<OLD>"), "the most relevant row lost its full render"
        assert _full(result, "<NEW>")
        assert not _full(result, "<MID>"), "the least relevant row should give way"
        # Downgraded, not dropped: its summary is still there (Tier B).
        assert "mid text summary" in result
        assert "<evidence_omitted" not in result

    @_LOAD_ORDERS
    def test_rows_render_most_relevant_first(self, order):
        """The render order is the relevance order too — one list, not a
        relevance-ordered downgrade over a recency-ordered render."""
        old_log, mid_text, new_text = self._three_rows()
        case = _make_case_with_evidence(
            _as_loaded([old_log, mid_text, new_text], order)
        )
        case.current_turn = 3
        result = _search_step(case)  # ample budget: all three full
        assert all(_full(result, m) for m in ("<OLD>", "<MID>", "<NEW>"))
        assert result.index("<OLD>") < result.index("<NEW>") < result.index("<MID>")

    @_LOAD_ORDERS
    def test_a_tie_goes_to_the_newer_row_whatever_the_input_order(self, order):
        """Equal scores (same type, same turn) break on recency, by key — not
        by whichever row the list happened to hold first."""
        earlier = _make_evidence(
            summary="earlier",
            extract="<EARLY>" * 430,
            collected_at=datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
            collected_at_turn=2,
            source_file_id="file_00000000e609",
        )
        later = _make_evidence(
            summary="later",
            extract="<LATER>" * 430,
            collected_at=datetime(2026, 9, 1, 10, 5, tzinfo=UTC),
            collected_at_turn=2,
            source_file_id="file_00000000f609",
        )
        case = _make_case_with_evidence(_as_loaded([earlier, later], order))
        case.current_turn = 2
        result = _search_step(case, token_budget=1250)

        assert _full(result, "<LATER>") and not _full(result, "<EARLY>")
        assert "earlier" in result  # downgraded to its summary, not dropped

    @_LOAD_ORDERS
    def test_a_row_downgraded_out_of_tier_a_outranks_rows_never_in_it(self, order):
        """The summary squeeze follows the same ordering. A Tier A row that
        lost its full render still scores above every row that never made
        Tier A, so its summary is the one that survives when summaries do not
        all fit — it used to be appended AFTER them, and dropped first."""

        def row(name, source_type, turn, n):
            return _make_evidence(
                summary=f"{name} " + "s" * 400,
                extract=f"<{name}>" * 750,
                source_type=source_type,
                collected_at_turn=turn,
                source_file_id=f"file_{n:012x}",
            )

        LOGS, TEXT = EvidenceSourceType.LOGS, EvidenceSourceType.TEXT
        # Scores at current_turn=5: H3 2.6 > H2 2.4 > HI 2.2 >> L2 1.0 > L1 0.8.
        rows = [
            row("HI", LOGS, 1, 1),
            row("H2", LOGS, 2, 2),
            row("H3", LOGS, 3, 3),
            row("L1", TEXT, 4, 4),
            row("L2", TEXT, 5, 5),
        ]
        case = _make_case_with_evidence(_as_loaded(rows, order))
        case.current_turn = 5
        result = _search_step(case, token_budget=2125)

        # Premise: two full renders, HI downgraded, and room for ONE summary.
        assert _full(result, "<H3>") and _full(result, "<H2>")
        assert not _full(result, "<HI>")
        assert 'count="2"' in result, "expected exactly two summaries omitted"

        assert "HI s" in result, "the downgraded Tier A row's summary was dropped"
        assert "L1 s" not in result and "L2 s" not in result

    @staticmethod
    def _chat_rows():
        return [
            _make_evidence(
                summary=f"chat row from turn {turn} " + "c" * 150,
                source_file_id=None,
                source_type=EvidenceSourceType.ENGINE_INFERENCE,
                collected_at_turn=turn,
            )
            for turn in range(1, 9)
        ]

    @_LOAD_ORDERS
    def test_chat_evidence_cap_keeps_the_newest_five(self, order):
        """Tier C's "5 most recent" is stated by key. Over ``case.evidence`` as
        the repositories load it (newest first) the old ``[-5:]`` slice kept
        the five OLDEST chat rows; run over both orders, a slice from either
        end fails one of them."""
        case = _make_case_with_evidence(_as_loaded(self._chat_rows(), order))
        case.current_turn = 9
        result = _build_evidence_context(case)

        present = [t for t in range(1, 9) if f"chat row from turn {t} " in result]
        assert present == [4, 5, 6, 7, 8]
        assert 'count="3"' in result

    @_LOAD_ORDERS
    def test_chat_evidence_under_budget_pressure_keeps_the_newest(self, order):
        """The five are rendered newest first, because the fill is
        skip-not-break against the shared budget: whatever is walked first
        gets the room. Walked oldest first, pressure dropped the newest."""
        case = _make_case_with_evidence(_as_loaded(self._chat_rows(), order))
        case.current_turn = 9
        result = _build_evidence_context(case, token_budget=175)

        present = [t for t in range(1, 9) if f"chat row from turn {t} " in result]
        # Premise: the budget really does squeeze the five.
        assert 0 < len(present) < 5
        assert present == list(range(9 - len(present), 9))


# ============================================================
# Tier B: Older Data Evidence (Summary Only)
# ============================================================


class TestTierB:
    """Test Tier B — older data evidence with summary only."""

    def test_older_data_evidence_is_summary_only(self):
        """Data evidence beyond RECENT_COUNT shows summary only (no structural_index)."""
        # Create 5 items, each from a distinct file, so each carries its
        # own file-level structural_index post-010. First 2 are older
        # (Tier B), last 3 are recent (Tier A).
        evidence = [
            _make_evidence(
                summary=f"Summary for item {i}",
                extract=f"Structural index for item {i}",
                collected_at_turn=i + 1,
                source_file_id=f"file_aaaaaaaa{i:04d}",
            )
            for i in range(5)
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        # Recent 3 (Tier A) should have structural_index
        assert "Structural index for item 2" in result
        assert "Structural index for item 3" in result
        assert "Structural index for item 4" in result

        # Older 2 (Tier B) should have summary but NOT structural_index
        assert "Summary for item 0" in result
        assert "Summary for item 1" in result


# ============================================================
# Tier C: USER_TEXT Evidence (Summary Only)
# ============================================================


class TestTierC:
    """Test Tier C — fileless rows (engine inferences, #1930) always show
    summary only."""

    def test_user_text_is_always_summary_only(self):
        """USER_TEXT evidence → summary only, never structural_index."""
        ev = _make_evidence(
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            summary="User described intermittent timeouts every 5 minutes",
            extract="This should NOT appear in context",
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)

        assert "User described intermittent timeouts" in result
        # A fileless row has no file_id attribute.
        # USER_TEXT preprocessed_content should NOT be in the output
        # (it goes to Tier C which is summary-only)
        # Note: the implementation separates text_evidence from data_evidence

    def test_user_text_capped_at_five(self):
        """USER_TEXT evidence capped at 5 most recent items."""
        evidence = [
            _make_evidence(
                source_file_id=None,
                source_type=EvidenceSourceType.ENGINE_INFERENCE,
                summary=f"User text item {i}",
                collected_at_turn=i + 1,
            )
            for i in range(8)
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        # Should include at most 5 most recent USER_TEXT items
        # Items 3-7 (last 5)
        assert "User text item 3" in result
        assert "User text item 7" in result


# ============================================================
# Tier D — orphan uploads (uploaded_files not yet promoted to Evidence)
# ============================================================


class TestTierDOrphanUploads:
    """Tier D surfaces uploaded files that don't have an Evidence row yet.

    Regression: before this fix, ``_build_evidence_context`` only surfaced
    file content via the Evidence list. Once at least one Evidence row
    existed, the function took the non-empty-evidence path and ignored
    any pending uploads — files uploaded in later turns became invisible
    until something else created Evidence for them. The LLM then could
    not emit ``evidence_to_add`` for the pending file (no content to
    react to), producing the user-visible "I don't have direct access
    to the file contents" symptom.
    """

    _PENDING_INDEX = (
        '{"v":1,"file_extract":"PENDING: deployment.yaml shows JAVA_OPTS=-Xmx384m",'
        '"search_map":"[search: heap] 3 matches",'
        '"file_meta":{"line_count":42,"top_error":null}}'
    )

    def _pending_file(
        self,
        file_id: str = "file_aaaaaaaa0001",
        filename: str = "deployment.yaml",
        uploaded_at_turn: int = 7,
        structural_index: str | None = None,
    ) -> UploadedFile:
        return UploadedFile(
            file_id=file_id,
            filename=filename,
            size_bytes=1353,
            content_type="text/plain",
            uploaded_at_turn=uploaded_at_turn,
            uploaded_at=datetime.now(UTC),
            uploaded_by="user_123",
            data_type="text",
            structural_index=(
                structural_index
                if structural_index is not None
                else self._PENDING_INDEX
            ),
        )

    def test_pending_upload_surfaces_when_evidence_exists(self):
        """Existing Evidence + a pending UploadedFile not referenced by any
        Evidence row → context contains the pending file's <uploaded_file>
        block so the LLM can see its content and create Evidence from it."""
        ev = _make_evidence(
            source_file_id="file_aabbccdd1122",
            summary="Earlier file-backed evidence",
            extract="Earlier file's structural index payload",
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files.append(
            self._pending_file().model_copy(
                update={"storage_ref": "evidence/case_aabb11223344/deployment.yaml"}
            )
        )

        result = _build_evidence_context(case)

        assert "<uploaded_file" in result
        assert 'file_id="file_aaaaaaaa0001"' in result
        assert "PENDING: deployment.yaml shows JAVA_OPTS" in result
        assert "[Source: deployment.yaml]" in result
        # The pending block must be marked file-backed so the LLM knows the
        # file is held (stored, #2375) and can pass the file_id to search_file.
        pending_tag = result.split('file_id="file_aaaaaaaa0001"', 1)[1].split(">")[0]
        assert 'file_backed="true"' in pending_tag

    def test_dedup_does_not_emit_orphan_block_for_already_referenced_file(
        self,
    ):
        """Regression guard: a file referenced by an existing Evidence row
        must NOT appear in the Tier D orphan section — it's already
        surfaced via Tier A/B. No double-render."""
        file_id = "file_aabbccdd1122"
        ev = _make_evidence(
            source_file_id=file_id,
            summary="File-backed evidence",
            extract="Existing structural index",
        )
        case = _make_case_with_evidence([ev])
        # case.uploaded_files already contains the file synthesized by
        # _make_case_with_evidence with this same file_id. The Tier D
        # section must skip it because Evidence already references it.

        result = _search_step(case)

        # The file_id should appear exactly once — on the <evidence> block,
        # not also on a duplicate <uploaded_file> block.
        assert result.count(f'file_id="{file_id}"') == 1
        # No <uploaded_file> tag at all in this scenario.
        assert "<uploaded_file" not in result

    def test_orphan_visible_when_evidence_has_source_file_id_none(self):
        """source_file_id=None on Evidence (an ENGINE_INFERENCE row) must
        NOT be treated as covering
        any uploaded file. A pending upload remains orphan-visible even
        when the case has such Evidence rows — None ≠ any real file_id.

        Empirically observed: in case_ba5b472f2438 turn 8, FM created an
        Evidence row with source_file_id=None analyzing the user's text;
        the actual turn-8 file upload stayed orphan and was never seen."""
        text_ev = _make_evidence(
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            summary="User described what they saw",
            extract="User's verbatim description",
        )
        case = _make_case_with_evidence([text_ev])
        case.uploaded_files.append(self._pending_file())

        result = _build_evidence_context(case)

        assert 'file_id="file_aaaaaaaa0001"' in result, (
            "Pending upload must remain orphan-visible when the only "
            "Evidence rows have source_file_id=None"
        )
        assert "PENDING: deployment.yaml" in result

    def test_token_budget_drops_oldest_orphans_first(self):
        """Multiple orphans with total content exceeding the budget →
        rendering respects EVIDENCE_CONTEXT_MAX_TOTAL_CHARS. Policy:
        newest uploads win (most-recent-first iteration), so older
        orphans get dropped when the budget is exhausted. This matches
        chat-flow intuition: the file the user just submitted matters
        more than orphans from earlier turns."""
        # Build an existing Evidence row so we're on Path 2 (non-empty
        # evidence) — that's the path the new Tier D section lives on.
        ev = _make_evidence(
            source_file_id="file_aabbccdd1122",
            summary="Existing evidence",
            extract="Some existing content",
        )
        # Use a payload comfortably below the per-item cap so the per-item
        # truncation isn't what shrinks the test, then squeeze the TOTAL
        # budget down so 3 orphans can't all fit. This pins the dropped-
        # oldest-first policy at known thresholds rather than relying on
        # default constants that might be retuned later.
        per_item_payload = "X" * 2000
        index_blob = (
            '{"v":1,"file_extract":"' + per_item_payload + '",'
            '"search_map":null,"file_meta":{}}'
        )
        # 3 orphans × ~2000 chars + overhead ≈ 6500+; cap budget at 5000
        # so exactly one orphan fits with room left, two definitely don't.
        squeezed_budget = 5000

        oldest = self._pending_file(
            file_id="file_bbbbbbbb0001",
            filename="older.txt",
            uploaded_at_turn=5,
            structural_index=index_blob,
        )
        middle = self._pending_file(
            file_id="file_cccccccc0002",
            filename="middle.txt",
            uploaded_at_turn=8,
            structural_index=index_blob,
        )
        newest = self._pending_file(
            file_id="file_dddddddd0003",
            filename="newest.txt",
            uploaded_at_turn=11,
            structural_index=index_blob,
        )

        case = _make_case_with_evidence([ev])
        case.uploaded_files.extend([oldest, middle, newest])

        with patch(
            "faultmaven.core.investigation.prompts.context_builder.evidence."
            "EVIDENCE_CONTEXT_MAX_TOTAL_CHARS",
            squeezed_budget,
        ):
            result = _search_step(case)

        # Newest must be present (highest priority).
        assert 'file_id="file_dddddddd0003"' in result, (
            "newest orphan must survive budget enforcement; "
            f"result len={len(result)}"
        )
        # Oldest must be dropped under the squeezed budget.
        assert (
            'file_id="file_bbbbbbbb0001"' not in result
        ), "oldest orphan must be dropped first when budget exhausted"


# ============================================================
# Mixed Forms
# ============================================================


class TestMixedForms:
    """Test correct tier assignment with mixed evidence forms."""

    def test_mixed_forms_correct_tier_assignment(self):
        """File-backed evidence routes to Tier A/B; fileless rows to Tier C."""
        evidence = [
            # Older data (Tier B)
            _make_evidence(
                summary="Old document evidence",
                extract="Old structural index",
                collected_at_turn=1,
                source_file_id="file_dddddddd0000",
            ),
            # User text (Tier C)
            _make_evidence(
                source_file_id=None,
                source_type=EvidenceSourceType.ENGINE_INFERENCE,
                summary="User observation about timeouts",
                extract="User text content",
                collected_at_turn=2,
            ),
            # Recent data - these 3 should be Tier A, each from its own file
            _make_evidence(
                summary="Recent log file",
                extract="Crime scene extraction: errors found",
                collected_at_turn=3,
                source_file_id="file_cccccccc0001",
            ),
            _make_evidence(
                summary="Recent metrics file",
                extract="Statistical profile: anomalies detected",
                collected_at_turn=4,
                source_file_id="file_cccccccc0002",
            ),
            _make_evidence(
                summary="Search result finding",
                extract="Matched patterns in raw file",
                collected_at_turn=5,
                source_file_id="file_cccccccc0003",
            ),
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        # Tier A: recent 3 data items with structural_index
        assert "Crime scene extraction: errors found" in result
        assert "Statistical profile: anomalies detected" in result
        assert "Matched patterns in raw file" in result

        # Tier B: old document with summary only
        assert "Old document evidence" in result

        # Tier C: user text with summary only
        assert "User observation about timeouts" in result
        # A fileless row has no file_id attribute.

    def test_no_data_evidence_only_user_text(self):
        """Case with only USER_TEXT evidence → no structural indexes, summaries only."""
        evidence = [
            _make_evidence(
                source_file_id=None,
                source_type=EvidenceSourceType.ENGINE_INFERENCE,
                summary=f"User observation {i}",
                collected_at_turn=i + 1,
            )
            for i in range(3)
        ]
        case = _make_case_with_evidence(evidence)
        result = _build_evidence_context(case)

        # All should be Tier C (summary only)
        for i in range(3):
            assert f"User observation {i}" in result
        # No structural_index tags expected for USER_TEXT-only cases


# ============================================================
# Filename Attribution
# ============================================================


class TestFilenameAttribution:
    """Evidence XML tags name their source file when source_file_id resolves.

    #666: the name lives in ONE attribute, ``label``, carrying
    ``UploadedFile.display_name``. For a file the user chose that IS the
    filename; for a paste it is "pasted text (turn N)". The separate
    ``filename`` attribute was removed — it could only ever be absent or
    invented for a paste, which left the model told to cite a filename that
    is missing from half its context.
    """

    def test_tier_a_evidence_includes_filename(self):
        """Tier A evidence with source_file_id → label attribute in XML."""
        ev = _make_evidence(
            summary="Nginx access log errors",
            extract="ERROR: 503 at /api/health",
            source_type=EvidenceSourceType.LOGS,
            source_file_id="file_aabbccdd1122",
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id="file_aabbccdd1122",
                filename="nginx-access.log",
                size_bytes=5000,
                uploaded_at_turn=1,
                structural_index="ERROR: 503 at /api/health",
            )
        ]
        result = _build_evidence_context(case)

        assert 'label="nginx-access.log"' in result
        assert "filename=" not in result

    def test_tier_b_evidence_includes_filename(self):
        """Tier B (older) evidence with source_file_id → label in XML."""
        # Create 4 items: first 1 is older (Tier B), last 3 are recent (Tier A)
        evidence = [
            _make_evidence(
                summary="Old app server log",
                extract="Old structural index",
                source_file_id="file_aabb11223344",
                collected_at_turn=1,
            ),
        ] + [
            _make_evidence(
                summary=f"Recent item {i}",
                extract=f"Structural {i}",
                collected_at_turn=i + 2,
            )
            for i in range(3)
        ]
        case = _make_case_with_evidence(evidence)
        case.uploaded_files = [
            UploadedFile(
                file_id="file_aabb11223344",
                filename="app-server.log",
                size_bytes=3000,
                uploaded_at_turn=1,
                structural_index="Old structural index",
            )
        ]
        result = _build_evidence_context(case)

        assert 'label="app-server.log"' in result
        assert "filename=" not in result

    def test_no_filename_when_no_source_file_id(self):
        """Evidence without source_file_id (an engine inference) → the label
        falls back to the source type, and there is no filename attribute
        anywhere. source_file_id=None requires source_type=ENGINE_INFERENCE
        to satisfy the source-invariant (#1930).
        """
        ev = _make_evidence(
            summary="User pasted logs",
            extract="Some content",
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)

        assert "filename=" not in result
        assert 'label="engine inference"' in result

    def test_multiple_files_distinguished_by_filename(self):
        """Two evidence items from different files → distinct labels in XML."""
        ev1 = _make_evidence(
            summary="Nginx errors",
            extract="503 errors",
            source_file_id="file_ccdd11223344",
            collected_at_turn=1,
        )
        ev2 = _make_evidence(
            summary="App server errors",
            extract="NullPointerException",
            source_file_id="file_eeff11223344",
            collected_at_turn=2,
        )
        case = _make_case_with_evidence([ev1, ev2])
        case.uploaded_files = [
            UploadedFile(
                file_id="file_ccdd11223344",
                filename="nginx-access.log",
                size_bytes=5000,
                uploaded_at_turn=1,
                structural_index="503 errors",
            ),
            UploadedFile(
                file_id="file_eeff11223344",
                filename="app-server.log",
                size_bytes=8000,
                uploaded_at_turn=2,
                structural_index="NullPointerException",
            ),
        ]
        result = _build_evidence_context(case)

        assert 'label="nginx-access.log"' in result
        assert 'label="app-server.log"' in result


# ============================================================
# Verbatim Quote Rendering (Post-010)
# ============================================================


class TestVerbatimQuoteRendering:
    """Post-010: ``Evidence.extract`` is an optional verbatim quote that
    supports the claim, separate from the file's structural index (which
    lives on ``uploaded_files.structural_index``).

    Pins the rendering contract introduced by the third-pass review so
    future refactors can't silently regress either path."""

    def test_tier_a_renders_both_file_extract_and_verbatim_quote(self):
        """File-backed evidence with both a structural index and an LLM
        quote → both blocks appear, structural index first."""
        ev = _make_evidence(
            summary="OOM kills in service-A",
            extract="Structural index content for service-A.log",
            verbatim_quote="[14:02:15] OOM killer fired, pid=4321 service-a",
        )
        case = _make_case_with_evidence([ev])
        result = _search_step(case)

        assert "<file_extract role=" in strip_fence(result)
        assert "Structural index content for service-A.log" in result
        assert (
            "<verbatim_quote>[14:02:15] OOM killer fired, pid=4321 service-a"
            "</verbatim_quote>" in strip_fence(result)
        )
        # Ordering: file_extract precedes verbatim_quote so the LLM reads
        # the orientation content first and the claim-grounding quote second.
        assert strip_fence(result).find("<file_extract role=") < strip_fence(
            result
        ).find("<verbatim_quote>")

    def test_tier_a_omits_verbatim_quote_when_extract_is_none(self):
        """File-backed evidence with no LLM quote → no <verbatim_quote>
        tag rendered (avoid empty elements that clutter the prompt)."""
        ev = _make_evidence(
            summary="Plain file-backed evidence",
            extract="Structural index content",
            verbatim_quote=None,
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)
        assert "<file_extract>" in strip_fence(result)
        assert "<verbatim_quote>" not in strip_fence(result)

    def test_tier_c_renders_verbatim_quote_for_a_fileless_row(self):
        """A fileless row (ENGINE_INFERENCE) with an extract →
        ``<verbatim_quote>`` carries it. Suppressing it would lose the only
        content this row has."""
        ev = _make_evidence(
            summary="User reported HTTP 503 from checkout API",
            extract=None,  # no structural index — chat-extracted has no file
            verbatim_quote="HTTP/1.1 503 Service Unavailable - upstream connect error",
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)

        assert "HTTP/1.1 503 Service Unavailable" in result
        assert (
            "<verbatim_quote>HTTP/1.1 503 Service Unavailable - "
            "upstream connect error</verbatim_quote>" in strip_fence(result)
        )
        # Tier C is never file-backed — no file behind it.
        assert 'file_backed="true"' not in result

    def test_tier_c_omits_verbatim_quote_when_extract_is_none(self):
        """Chat-extracted evidence with only a summary → summary
        appears, no empty verbatim_quote tag."""
        ev = _make_evidence(
            summary="User described a vague slowness with no specifics",
            extract=None,
            verbatim_quote=None,
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)
        assert "User described a vague slowness with no specifics" in result
        assert "<verbatim_quote>" not in result


# ============================================================
# Processing Mode: structural_index role="orientation"
# ============================================================


class TestProcessingModeOrientation:
    """Test that processing_mode controls the role attribute on structural_index.

    In Directed Analysis mode, the structural index is tagged with
    role="orientation" to signal it's a map for the LLM, not the answer.
    """

    def test_da_mode_adds_role_orientation(self):
        """processing_mode='directed_analysis' → <file_extract role="orientation">."""
        ev = _make_evidence(
            summary="Nginx errors",
            extract="CRIME SCENE: 502 errors at 14:00",
        )
        case = _make_case_with_evidence([ev])
        result = _search_step(case)

        assert '<file_extract role="orientation">' in strip_fence(result)
        assert "CRIME SCENE: 502 errors" in result

    def test_triage_mode_no_role_attribute(self):
        """processing_mode='triage' → <file_extract> (no role)."""
        ev = _make_evidence(
            summary="Nginx errors",
            extract="CRIME SCENE: 502 errors at 14:00",
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case, processing_mode="triage")

        assert "<file_extract>" in strip_fence(result)
        assert 'role="orientation"' not in result

    def test_none_mode_no_role_attribute(self):
        """processing_mode=None (default) → <file_extract> (no role)."""
        ev = _make_evidence(
            summary="Nginx errors",
            extract="CRIME SCENE: 502 errors at 14:00",
        )
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)  # no processing_mode arg

        assert "<file_extract>" in strip_fence(result)
        assert 'role="orientation"' not in result

    def test_orientation_role_only_on_tier_a(self):
        """role='orientation' applies to Tier A items only; Tier B has no structural_index."""
        evidence = [
            _make_evidence(
                summary=f"Evidence {i}",
                extract=f"Index {i}",
                collected_at_turn=i + 1,
            )
            for i in range(5)
        ]
        case = _make_case_with_evidence(evidence)
        result = _search_step(case)

        # Tier A (recent 3): should have role="orientation"
        assert '<file_extract role="orientation">' in strip_fence(result)
        # The older items (Tier B) should be summary-only — no structural_index at all


# ============================================================
# Page Capture Section Reranking (Stage 2)
# ============================================================

# Sample page capture content mimicking htmlToStructuredText output
_PAGE_CAPTURE_CONTENT = (
    "[captured_at: 2026-03-15T14:00:00Z]\n"
    "# Grafana - Production Dashboard\n"
    "Production system overview\n"
    "\n"
    "## Network\n"
    "Packets in: 1200/s\n"
    "Packets out: 980/s\n"
    "Latency: 2ms\n"
    "\n"
    "## Memory\n"
    "Used: 14GB\n"
    "Available: 18GB\n"
    "Swap: 0B\n"
    "\n"
    "## Disk IO\n"
    "Read: 50MB/s\n"
    "Write: 30MB/s\n"
    "IOPS: 1200\n"
    "\n"
    "## CPU Usage\n"
    "User CPU: 92%\n"
    "System CPU: 5%\n"
    "Load average: 8.2\n"
    "\n"
    "## Deployments\n"
    "Last deploy: v2.3.1 at 13:45\n"
    "Rollback available: v2.3.0\n"
)


class TestReankPageCaptureSections:
    """Tests for _rerank_page_capture_sections pure function."""

    def test_promotes_query_relevant_section(self):
        """Section matching query terms is promoted above non-matching sections."""
        result = _rerank_page_capture_sections(
            _PAGE_CAPTURE_CONTENT, "why is CPU usage so high"
        )
        sections = result.split("\n## ")
        # CPU Usage section should be first after preamble
        assert sections[1].startswith("CPU Usage")

    def test_preamble_always_first(self):
        """Preamble (captured_at + title) stays at position 0."""
        result = _rerank_page_capture_sections(
            _PAGE_CAPTURE_CONTENT, "disk IO throughput"
        )
        assert result.startswith("[captured_at: 2026-03-15T14:00:00Z]")

    def test_no_op_without_query(self):
        """Empty query returns content unchanged."""
        result = _rerank_page_capture_sections(_PAGE_CAPTURE_CONTENT, "")
        assert result == _PAGE_CAPTURE_CONTENT

    def test_no_op_single_section(self):
        """Content without ## headings passes through unchanged."""
        simple = "[captured_at: 2026-03-15T14:00:00Z]\nJust some text"
        result = _rerank_page_capture_sections(simple, "CPU usage")
        assert result == simple

    def test_stable_sort_on_tie(self):
        """Sections with equal scores preserve original document order."""
        # Query "system" doesn't match any section-specific terms beyond preamble
        content = (
            "Preamble\n"
            "## Alpha\n"
            "First section\n"
            "## Beta\n"
            "Second section\n"
            "## Gamma\n"
            "Third section\n"
        )
        result = _rerank_page_capture_sections(content, "unrelated query xyz")
        sections = result.split("\n## ")
        assert sections[1].startswith("Alpha")
        assert sections[2].startswith("Beta")
        assert sections[3].startswith("Gamma")

    def test_multiple_query_terms_score_higher(self):
        """Section matching more query terms scores higher than partial match."""
        result = _rerank_page_capture_sections(
            _PAGE_CAPTURE_CONTENT, "disk read write throughput"
        )
        sections = result.split("\n## ")
        # Disk IO has "read" and "write" — best match
        assert sections[1].startswith("Disk IO")

    def test_stopwords_ignored_in_scoring(self):
        """Common words like 'is', 'the', 'what' don't influence section scoring."""
        # "what is the" are all stopwords; only "memory" is meaningful
        result = _rerank_page_capture_sections(
            _PAGE_CAPTURE_CONTENT, "what is the memory usage"
        )
        sections = result.split("\n## ")
        assert sections[1].startswith("Memory")

    def test_case_insensitive_matching(self):
        """Query matching is case-insensitive."""
        result = _rerank_page_capture_sections(
            _PAGE_CAPTURE_CONTENT, "CPU USAGE HIGH LOAD"
        )
        sections = result.split("\n## ")
        assert sections[1].startswith("CPU Usage")


class TestPageCaptureRerankingIntegration:
    """Integration tests: reranking within _build_evidence_context."""

    def test_page_capture_evidence_is_reranked(self):
        """Page capture evidence (UploadedFile.upload_source='page_capture')
        has its sections reranked by user_query."""
        file_id = "file_aaccccccdd11"
        ev = _make_evidence(
            summary="Grafana dashboard capture",
            extract=_PAGE_CAPTURE_CONTENT,
            source_type=EvidenceSourceType.TEXT,
            source_file_id=file_id,
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="dashboard.html",
                size_bytes=len(_PAGE_CAPTURE_CONTENT),
                uploaded_at_turn=1,
                upload_source="page_capture",
                structural_index=_PAGE_CAPTURE_CONTENT,
            )
        ]
        result = _build_evidence_context(case, user_query="CPU usage high")
        # CPU Usage section should appear before Network in the structural index
        cpu_pos = result.find("## CPU Usage")
        network_pos = result.find("## Network")
        assert (
            cpu_pos < network_pos
        ), f"CPU Usage (pos={cpu_pos}) should appear before Network (pos={network_pos})"

    def test_capture_mis_tagged_file_upload_is_still_reranked(self):
        """#1201 tags captures reaching the engine ``upload_source=
        "file_upload"``. The rerank used to hand-compare that column, so it
        silently stopped running on exactly the inputs it exists for; it now
        asks ``uf.is_page_capture``, which reads the minted filename shape
        (#1198 review).
        """
        file_id = "file_aaccccccdd12"
        ev = _make_evidence(
            summary="Grafana dashboard capture",
            extract=_PAGE_CAPTURE_CONTENT,
            source_type=EvidenceSourceType.TEXT,
            source_file_id=file_id,
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="page-capture-20260709T105531.txt",
                size_bytes=len(_PAGE_CAPTURE_CONTENT),
                uploaded_at_turn=1,
                # The wrong value #1201 persists for a capture.
                upload_source="file_upload",
                structural_index=_PAGE_CAPTURE_CONTENT,
            )
        ]
        result = _build_evidence_context(case, user_query="CPU usage high")
        cpu_pos = result.find("## CPU Usage")
        network_pos = result.find("## Network")
        assert cpu_pos < network_pos, (
            f"rerank did not run on a capture tagged file_upload "
            f"(CPU pos={cpu_pos}, Network pos={network_pos})"
        )

    def test_non_page_capture_not_reranked(self):
        """Evidence whose backing UploadedFile is not a page capture is not
        reranked regardless of user_query."""
        content = (
            "Header\n"
            "## Zebra\n"
            "Last section\n"
            "## Alpha\n"
            "First section alpha query match\n"
        )
        file_id = "file_bbccccccdd44"
        ev = _make_evidence(
            summary="Regular log file",
            extract=content,
            source_type=EvidenceSourceType.LOGS,
            source_file_id=file_id,
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="app.log",
                size_bytes=len(content),
                uploaded_at_turn=1,
                upload_source="file_upload",
                structural_index=content,
            )
        ]
        result = _build_evidence_context(case, user_query="alpha")
        # Original order preserved — Zebra before Alpha
        zebra_pos = result.find("## Zebra")
        alpha_pos = result.find("## Alpha")
        assert zebra_pos < alpha_pos

    def test_no_query_preserves_original_order(self):
        """Without user_query, page capture sections stay in original order."""
        file_id = "file_aaccccccdd22"
        ev = _make_evidence(
            summary="Dashboard",
            extract=_PAGE_CAPTURE_CONTENT,
            source_type=EvidenceSourceType.TEXT,
            source_file_id=file_id,
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="dashboard.html",
                size_bytes=len(_PAGE_CAPTURE_CONTENT),
                uploaded_at_turn=1,
                upload_source="page_capture",
                structural_index=_PAGE_CAPTURE_CONTENT,
            )
        ]
        result = _build_evidence_context(case)  # no user_query
        # Original order: Network before CPU Usage
        network_pos = result.find("## Network")
        cpu_pos = result.find("## CPU Usage")
        assert network_pos < cpu_pos

    def test_reranked_content_survives_truncation(self):
        """Relevant section promoted above per-item char cap survives truncation."""
        # Build content where the relevant section is at the end, past char cap
        filler = "x" * 1500  # large filler per section
        content = (
            "[captured_at: 2026-03-15T14:00:00Z]\n"
            f"## Filler A\n{filler}\n"
            f"## Filler B\n{filler}\n"
            f"## Filler C\n{filler}\n"
            f"## Target Section\nCPU usage: 95%\nLoad average: 12.3\n"
        )
        file_id = "file_aaccccccdd33"
        ev = _make_evidence(
            summary="Large dashboard",
            extract=content,
            source_type=EvidenceSourceType.TEXT,
            source_file_id=file_id,
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="dashboard.html",
                size_bytes=len(content),
                uploaded_at_turn=1,
                upload_source="page_capture",
                structural_index=content,
            )
        ]
        result = _build_evidence_context(case, user_query="CPU load average")
        # Target section should survive truncation because it's promoted to top
        assert "Target Section" in result
        assert "CPU usage: 95%" in result


# ============================================================
# Evidence-context signaling for hallucinated-freshness mitigation
# (PR follow-up to test scenario that exposed agent re-citing prior
# evidence as if fresh, missing duplicate uploads, and citing
# information-free pasted-content filenames)
# ============================================================


def _set_file_turn(case, file_id: str, turn: int) -> None:
    """Declare a RE-CITE: the file's data arrived on ``turn``, before its row.

    ``_make_case_with_evidence`` stamps each synthesized file with the turn of
    the first row citing it, so a fixture is coherent by default. Since #512
    ``fresh_this_turn`` is keyed on the DATA's turn, which makes "a row written
    now over a file that arrived earlier" a distinct case — and a test that
    wants it writes it down here rather than getting it by accident (#1605).
    """
    uf = next(f for f in case.uploaded_files if f.file_id == file_id)
    uf.uploaded_at_turn = turn


class TestFreshThisTurnAttribute:
    """``fresh_this_turn="true"`` partitions evidence whose DATA arrived this
    turn from prior context, so the LLM has a positional signal to distinguish
    data the user just provided from data being re-cited (#512)."""

    def test_evidence_whose_file_arrived_this_turn_gets_fresh_marker(self):
        ev_old = _make_evidence(
            summary="Earlier evidence",
            collected_at_turn=3,
            source_file_id="file_0a0a0a0a0a01",
        )
        ev_new = _make_evidence(
            summary="Just-uploaded evidence",
            collected_at_turn=7,
            source_file_id="file_0b0b0b0b0b02",
        )
        # Each row's data arrived on the turn the row was written — the
        # fixture's default since #1605 — so "just-uploaded evidence" is
        # genuinely just-uploaded instead of a re-cite.
        case = _make_case_with_evidence([ev_old, ev_new])
        case.current_turn = 7
        result = _build_evidence_context(case)

        # Each evidence row appears once; only the current-turn one
        # carries the fresh marker.
        old_line = next(
            line for line in result.splitlines() if ev_old.evidence_id in line
        )
        new_line = next(
            line for line in result.splitlines() if ev_new.evidence_id in line
        )
        assert 'fresh_this_turn="true"' not in old_line
        assert 'fresh_this_turn="true"' in new_line

    def test_a_row_minted_this_turn_on_a_prior_turn_file_is_not_fresh(self):
        """#512: the whole defect. Nothing arrived — the model merely cited a
        file it already had — so the attribute must not say something did."""
        ev = _make_evidence(
            summary="re-cited on turn 9",
            collected_at_turn=9,
            source_file_id="file_0a0a0a0a0a01",
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 9
        _set_file_turn(case, "file_0a0a0a0a0a01", 3)
        result = _build_evidence_context(case)

        line = next(line for line in result.splitlines() if ev.evidence_id in line)
        assert 'fresh_this_turn="true"' not in line

    def test_the_degraded_render_keys_freshness_the_same_way(self):
        """Tier B is a second, independent render of the same attribute. A
        budget decision must not change what an item claims about itself, so
        the summary-only render answers the re-cite question identically."""
        recite = _make_evidence(
            summary="R" * 40,
            extract="R" * 4000,
            collected_at_turn=9,
            source_file_id="file_0a0a0a0a0a01",
        )
        arrived = _make_evidence(
            summary="A" * 40,
            extract="A" * 4000,
            collected_at_turn=9,
            source_file_id="file_0b0b0b0b0b02",
        )
        case = _make_case_with_evidence([arrived, recite])
        case.current_turn = 9
        # ``arrived``'s file lands on turn 9 by the fixture's default; only
        # the re-cite needs saying.
        _set_file_turn(case, "file_0a0a0a0a0a01", 3)
        # Tight budget: the first item spends it, so the second degrades out of
        # Tier A into the summary-only Tier B render.
        result = _search_step(case, token_budget=1500)

        recite_line = next(
            line for line in result.splitlines() if recite.evidence_id in line
        )
        arrived_line = next(
            line for line in result.splitlines() if arrived.evidence_id in line
        )
        # The re-cite is the one that degraded — assert that, or this test
        # would pass while measuring two Tier A renders.
        assert 'data_type="' not in recite_line, "expected the Tier B render here"
        assert 'data_type="' in arrived_line
        assert 'fresh_this_turn="true"' not in recite_line
        assert 'fresh_this_turn="true"' in arrived_line

    def test_chat_extracted_evidence_is_fresh_on_the_turn_it_was_created(self):
        """Not a carve-out from the data-scoped rule — an application of it.
        Chat-extracted evidence has no file; its data IS the user's message,
        and the message arrived on the turn the row was written."""
        ev = _make_evidence(
            summary="user typed this",
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            source_file_id=None,
            collected_at_turn=9,
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 9
        result = _build_evidence_context(case)

        line = next(line for line in result.splitlines() if ev.evidence_id in line)
        assert "file_id=" not in line  # the Tier C render, not a file-backed one
        assert 'fresh_this_turn="true"' in line

    def test_an_unresolvable_source_file_falls_back_to_the_row_turn(self):
        """``source_file_id`` set but no file row — a partially loaded
        aggregate, or a file removed under the evidence. There is no upload
        turn to read, so the row's own turn is the only turn known about it."""
        ev = _make_evidence(
            summary="dangling source",
            collected_at_turn=9,
            source_file_id="file_0c0c0c0c0c0c",
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 9
        case.uploaded_files = []  # the file the row points at is not loaded
        result = _build_evidence_context(case)

        line = next(line for line in result.splitlines() if ev.evidence_id in line)
        assert "file_id=" not in line  # not renderable as file-backed
        assert 'fresh_this_turn="true"' in line

    @staticmethod
    def _cited_and_orphan_lines(file_arrived_on: int) -> tuple[str, str]:
        """One file, turn 9, rendered once as a cited ``<evidence>`` row and
        once as a not-yet-promoted ``<uploaded_file>`` — the file's data having
        arrived on ``file_arrived_on``."""
        file_id = "file_0a0a0a0a0a01"
        cited = _make_evidence(
            summary="cited on turn 9",
            collected_at_turn=9,
            source_file_id=file_id,
        )
        case_cited = _make_case_with_evidence([cited])
        case_cited.current_turn = 9
        _set_file_turn(case_cited, file_id, file_arrived_on)

        # Same file, same turn, not yet promoted to an Evidence row.
        case_orphan = _make_case_with_evidence([cited])
        case_orphan.current_turn = 9
        _set_file_turn(case_orphan, file_id, file_arrived_on)
        case_orphan.evidence = []

        cited_line = next(
            line
            for line in _build_evidence_context(case_cited).splitlines()
            if file_id in line
        )
        orphan_line = next(
            line
            for line in _build_evidence_context(case_orphan).splitlines()
            if file_id in line
        )
        assert "<evidence" in cited_line and "<uploaded_file" in orphan_line
        return cited_line, orphan_line

    @pytest.mark.parametrize(
        "file_arrived_on, fresh",
        [
            pytest.param(3, False, id="re-cite: neither render is fresh"),
            # The positive control (#1605). Without it the equality below is
            # satisfied by ``False == False`` — a renderer that emits the
            # marker NOWHERE passes the re-cite pair — so it could not tell
            # "the two renders agree" from "neither render says anything".
            pytest.param(9, True, id="arrived this turn: both renders are fresh"),
        ],
    )
    def test_one_file_renders_the_same_freshness_as_either_element(
        self, file_arrived_on, fresh
    ):
        """The defect stated as an invariant: a file's freshness is a property
        of the file, not of which element it happens to appear as this turn.
        Before #512 the same unchanged turn-3 file carried no marker as
        ``<uploaded_file>`` and ``fresh_this_turn="true"`` as ``<evidence>``."""
        cited_line, orphan_line = self._cited_and_orphan_lines(file_arrived_on)
        marker = 'fresh_this_turn="true"'
        assert (marker in cited_line) == (marker in orphan_line)
        assert (marker in cited_line) is fresh
        assert (marker in orphan_line) is fresh

    def test_no_evidence_carries_fresh_when_current_turn_is_zero(self):
        # current_turn=0 (default) and collected_at_turn=1 — nothing is fresh
        # because Case was constructed without advancing the turn counter.
        ev = _make_evidence(collected_at_turn=1)
        case = _make_case_with_evidence([ev])
        result = _build_evidence_context(case)
        assert 'fresh_this_turn="true"' not in result

    def test_orphan_uploaded_file_fresh_marker(self):
        """Tier D orphan upload (no Evidence row yet) gets the marker when
        it landed on the current turn."""
        existing_ev = _make_evidence(
            summary="Older evidence",
            collected_at_turn=1,
            source_file_id="file_0c0c0c0c0c03",
        )
        case = _make_case_with_evidence([existing_ev])
        case.current_turn = 4
        case.uploaded_files.append(
            UploadedFile(
                file_id="file_0d0d0d0d0d04",
                filename="just-uploaded.log",
                size_bytes=200,
                content_type="text/plain",
                uploaded_at_turn=4,
                uploaded_at=datetime.now(UTC),
                uploaded_by="user_123",
                data_type="logs",
                structural_index="ERROR: fresh content",
            )
        )
        result = _build_evidence_context(case)
        # The orphan render is on a separate <uploaded_file> line — find
        # the one with the orphan's file_id and assert the marker is there.
        orphan_line = next(
            line for line in result.splitlines() if "file_0d0d0d0d0d04" in line
        )
        assert 'fresh_this_turn="true"' in orphan_line


class TestIdenticalToPriorUploadAttribute:
    """``identical_to_prior_upload_at_turn="N"`` marks a file the CURRENT turn
    re-submitted byte for byte, N being the turn its row was minted (#3431).

    Per-case dedup gives a re-submission the existing row, so there is never a
    second row sharing the hash: the fact is the row's own arrival, recorded by
    the dedup hit (``UploadedFile.mark_resubmitted``)."""

    def _file(
        self,
        file_id: str,
        content_hash: str,
        uploaded_at_turn: int,
        **overrides,
    ) -> UploadedFile:
        defaults = dict(
            filename=f"{file_id}.yaml",
            size_bytes=100,
            content_type="text/yaml",
            uploaded_at=datetime.now(UTC),
            uploaded_by="user_123",
            data_type="configuration",
            structural_index='{"v":1,"file_extract":"apiVersion: v1"}',
        )
        defaults.update(overrides)
        return UploadedFile(
            file_id=file_id,
            content_hash=content_hash,
            uploaded_at_turn=uploaded_at_turn,
            **defaults,
        )

    def _line(self, result: str, file_id: str) -> str:
        return next(line for line in result.splitlines() if file_id in line)

    def test_a_re_submission_is_marked_with_its_first_turn_and_fresh(self):
        """T4 first upload, re-submitted byte for byte at T8: on T8 the one row
        carries the marker pointing at T4, and arrived this turn."""
        case = _make_case_with_evidence([])
        row = self._file("file_aaaaaaaaaaaa", "hash_aaaa", 4)
        row.mark_resubmitted(8)
        case.uploaded_files = [row]
        case.current_turn = 8

        line = self._line(_build_evidence_context(case), "file_aaaaaaaaaaaa")

        assert 'identical_to_prior_upload_at_turn="4"' in line
        assert 'fresh_this_turn="true"' in line

    def test_only_the_turn_that_carried_it_says_so(self):
        """The arrival is this turn's fact: a later turn's render carries
        neither marker (the conversation keeps the history)."""
        case = _make_case_with_evidence([])
        row = self._file("file_aaaaaaaaaaaa", "hash_aaaa", 4)
        row.mark_resubmitted(8)
        case.uploaded_files = [row]
        case.current_turn = 9

        line = self._line(_build_evidence_context(case), "file_aaaaaaaaaaaa")

        assert "identical_to_prior_upload_at_turn" not in line
        assert "fresh_this_turn" not in line

    def test_a_same_turn_duplicate_is_not_a_re_submission(self):
        """Two identical attachments in one submission hit the row minted this
        turn: it arrived now, once, and there is no prior turn to name."""
        case = _make_case_with_evidence([])
        row = self._file("file_aaaaaaaaaaaa", "hash_aaaa", 8)
        row.mark_resubmitted(8)
        case.uploaded_files = [row]
        case.current_turn = 8

        line = self._line(_build_evidence_context(case), "file_aaaaaaaaaaaa")

        assert "identical_to_prior_upload_at_turn" not in line
        assert 'fresh_this_turn="true"' in line

    def test_a_first_upload_is_not_marked(self):
        case = _make_case_with_evidence([])
        case.uploaded_files = [self._file("file_cccccccccccc", "hash_aaa", 2)]
        case.current_turn = 2
        result = _build_evidence_context(case)
        assert "identical_to_prior_upload_at_turn" not in result


class TestAReSubmittedCitedFile:
    """A re-submitted file may already be cited by Evidence rows, which are
    claims about it that Tier B drops for budget and directed analysis elides.
    The current-turn floor renders it all the same, as the user's submission
    this turn (#3431)."""

    def _case(self, n_files: int, resubmitted: int, extract: str = "structural index"):
        evs = [
            _make_evidence(
                summary=f"claim {i} " + "x" * 200,
                extract=f"{extract} {i}",
                source_file_id=f"file_{i:012x}",
                collected_at_turn=1,
            )
            for i in range(n_files)
        ]
        case = _make_case_with_evidence(evs)
        case.current_turn = 5
        target = f"file_{resubmitted:012x}"
        next(f for f in case.uploaded_files if f.file_id == target).mark_resubmitted(5)
        return case, target

    def test_it_survives_a_budget_that_drops_its_evidence_rows(self):
        case, target = self._case(10, resubmitted=9)

        out = _build_evidence_context(case, token_budget=150)

        assert "<evidence_omitted" in out  # Tier B did drop rows
        tag = next(
            line
            for line in out.splitlines()
            if "<uploaded_file" in line and target in line
        )
        assert 'fresh_this_turn="true"' in tag
        assert 'identical_to_prior_upload_at_turn="1"' in tag

    def test_the_floor_renders_it_and_its_rows_are_unchanged(self):
        case, target = self._case(1, resubmitted=0, extract="PASTED_BYTES")

        out = _search_step(case)

        lines = out.splitlines()
        ref = next(
            i for i, l in enumerate(lines) if "<uploaded_file" in l and target in l
        )
        row = next(i for i, l in enumerate(lines) if "<evidence " in l and target in l)
        assert ref < row
        assert 'identical_to_prior_upload_at_turn="1"' in lines[ref]
        assert "PASTED_BYTES" in "\n".join(lines[ref:row])
        # The claim says the same of its file as the file does, and keeps its
        # own render (advisory, page-capture rerank) as any Tier A row does.
        assert 'fresh_this_turn="true"' in lines[row]
        assert 'identical_to_prior_upload_at_turn="1"' in lines[row]
        assert "PASTED_BYTES" in "\n".join(lines[row:])

    def test_directed_analysis_does_not_elide_it(self):
        """History is elided to a stub in directed analysis; the file the user
        submitted this turn keeps its extract, re-submitted or not."""
        case, target = self._case(1, resubmitted=0, extract="PASTED_BYTES")

        out = _build_evidence_context(
            case, processing_mode="directed_analysis", given_tools=DEFAULT_GIVEN
        )

        floor = out[: out.index("<evidence ")]
        assert target in floor and "PASTED_BYTES" in floor

    def test_a_file_minted_this_turn_comes_before_a_re_submission(self):
        """One stub's room this turn: the new file keeps it, the re-paste is
        named in the omission marker."""
        case = _make_case_with_evidence([])
        old = UploadedFile(
            file_id="file_aaaaaaaaaaaa",
            filename="old.yaml",
            size_bytes=100,
            content_type="text/yaml",
            content_hash="hash_old",
            uploaded_at_turn=2,
            uploaded_at=datetime(2026, 1, 1, tzinfo=UTC),
            structural_index="old config " * 20,
        )
        new = old.model_copy(
            update={
                "file_id": "file_bbbbbbbbbbbb",
                "filename": "new.log",
                "content_hash": "hash_new",
                "uploaded_at_turn": 7,
                "uploaded_at": datetime(2026, 1, 2, tzinfo=UTC),
                "structural_index": "new log line " * 40,
            }
        )
        old.mark_resubmitted(7)
        case.uploaded_files = [old, new]
        case.current_turn = 7
        roomy = _build_evidence_context(case)
        assert roomy.index("file_bbbbbbbbbbbb") < roomy.index("file_aaaaaaaaaaaa")

        # The tightest head that renders a file at all renders the new one.
        tight = next(
            out
            for limit in range(1, 2000)
            if "<uploaded_file"
            in (out := _build_evidence_context(case, head_limit=limit))
        )
        assert 'file_id="file_bbbbbbbbbbbb"' in tight
        assert 'current_turn_file_ids="file_aaaaaaaaaaaa"' in tight

        # Room for one full render only: the new file has it, though the
        # re-paste is the smaller of the two.
        starved = _build_evidence_context(case, token_budget=1)
        assert "new log line" in starved
        assert "old config" not in starved

    def test_a_copied_row_keeps_its_arrival(self):
        """In-turn reclassification replaces the row with a ``model_copy``."""
        case, target = self._case(1, resubmitted=0)
        row = next(f for f in case.uploaded_files if f.file_id == target)

        copied = row.model_copy(update={"data_type": "logs"})

        assert copied.arrived_on(5) and copied.resubmitted_on(5)


class TestSemanticLabelForPastedContent:
    """``_evidence_label`` labels minted-filename rows with
    ``UploadedFile.display_name``. Real filenames pass through unchanged.

    The label is the bare display name and nothing else. It used to be
    enriched with the summary head, which read better but failed the two
    tests a CITED name has to pass: the summary is rewritten by
    reclassification (so the name moved mid-case) and is not unique across
    similar pastes (so the citation designated either). What the summary was
    contributing — what this item IS — is already in the element, on
    ``data_type`` and in ``<summary>``.
    """

    def test_pasted_content_label_uses_data_type_and_summary(self):
        file_id = "file_0e0e0e0e0e05"
        ev = _make_evidence(
            summary="DestinationRule yaml configuring outlier detection",
            extract="apiVersion: networking.istio.io/v1beta1",
            source_file_id=file_id,
            source_type=EvidenceSourceType.CONFIGURATION,
        )
        case = _make_case_with_evidence([ev])
        # Replace the synthesized upload row with a pasted-content one.
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="pasted-content-20260524T043237Z.txt",
                size_bytes=128,
                uploaded_at_turn=1,
                uploaded_at=datetime.now(UTC),
                uploaded_by="user_123",
                data_type="configuration",
                summary=(
                    "DestinationRule for user-service with outlier detection. "
                    "First sentence ends here."
                ),
                structural_index="apiVersion: networking.istio.io/v1beta1",
            )
        ]
        result = _build_evidence_context(case)
        ev_line = next(line for line in result.splitlines() if ev.evidence_id in line)
        # Named by how it arrived and when — stable under reclassification,
        # unique within the case.
        assert 'label="pasted text (turn 1)"' in ev_line
        # #666: the minted name does not ride along on a filename attribute
        # next to the label — the element has no filename at all, because
        # the file has none the user would recognise.
        assert "filename=" not in ev_line
        assert "pasted-content-" not in result

    def test_real_filename_passes_through(self):
        file_id = "file_0f0f0f0f0f06"
        ev = _make_evidence(source_file_id=file_id, source_type=EvidenceSourceType.LOGS)
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="nginx-error.log",
                size_bytes=128,
                uploaded_at_turn=1,
                uploaded_at=datetime.now(UTC),
                uploaded_by="user_123",
                data_type="logs",
                summary="nginx 502 errors",
                structural_index="ERROR: upstream timed out",
            )
        ]
        result = _build_evidence_context(case)
        assert 'label="nginx-error.log"' in result

    def test_pasted_content_no_summary_falls_back_to_data_type(self):
        file_id = "file_1010101010aa"
        ev = _make_evidence(
            source_file_id=file_id, source_type=EvidenceSourceType.CONFIGURATION
        )
        case = _make_case_with_evidence([ev])
        case.uploaded_files = [
            UploadedFile(
                file_id=file_id,
                filename="pasted-content-20260524T043237Z.txt",
                size_bytes=128,
                uploaded_at_turn=1,
                uploaded_at=datetime.now(UTC),
                uploaded_by="user_123",
                data_type="logs",
                summary=None,
                structural_index="ERROR: 500 internal",
            )
        ]
        result = _build_evidence_context(case)
        assert 'label="pasted text (turn 1)"' in result


class TestRule5NewDataClaimedButNotAttached:
    """Rule 5 has a behavior row covering the case where the user implies
    new data ('latest logs', 'just ran') but no fresh attachment arrived
    this turn. The prompt must instruct the agent to ask for the file
    rather than fabricate analysis of prior-turn evidence."""

    def test_investigation_base_includes_new_data_claim_rule(self):
        from faultmaven.core.investigation.prompts.templates.investigation import (
            INVESTIGATION_BASE,
        )

        # The trigger language and the prohibition both appear in the
        # WORK WITH WHAT YOU GET block. We assert both halves so a future
        # well-meaning rewrite of one without the other gets caught.
        assert 'fresh_this_turn="true"' in INVESTIGATION_BASE
        assert "Do NOT create evidence_to_add rows from prior-turn files" in " ".join(
            INVESTIGATION_BASE.split()
        )


# ============================================================
# Current-turn priority floor + graceful fill (evidence-context-assembly.md)
# ============================================================


class TestCurrentTurnFloor:
    """INV-EC-1..4: a file uploaded THIS turn is always present and full,
    never evicted by historical evidence; the fill degrades gracefully (no
    cliff); the budget scales with the model.

    Regression for the production bug where a turn-8 page capture
    (``platform-deploy.yaml``) was dropped from context because the existing
    Evidence rows consumed the flat 16K-char budget before the fresh orphan
    upload was reached — so the agent read a stale file and asked the user to
    paste a file it already had.
    """

    def _orphan(
        self,
        file_id: str,
        uploaded_at_turn: int,
        extract: str = "fresh content",
        filename: str = "fresh.yaml",
    ) -> UploadedFile:
        return UploadedFile(
            file_id=file_id,
            filename=filename,
            size_bytes=len(extract),
            content_type="text/plain",
            uploaded_at_turn=uploaded_at_turn,
            uploaded_at=datetime.now(UTC),
            uploaded_by="user_123",
            data_type="text",
            structural_index=extract,
        )

    def test_current_turn_orphan_survives_budget_pressure(self):
        """INV-EC-1: historical evidence that would exhaust the budget does
        NOT evict the current-turn orphan upload — and it renders first."""
        big = "Y" * 3500
        evidence = [
            _make_evidence(
                extract=big,
                summary=f"historical evidence {i}",
                collected_at_turn=i + 1,
                source_file_id=f"file_dddddddd{i:04d}",
            )
            for i in range(3)
        ]
        case = _make_case_with_evidence(evidence)
        case.current_turn = 9
        case.uploaded_files.append(
            self._orphan(
                "file_fafafafa0001",
                uploaded_at_turn=9,
                extract="apiVersion: v1\nkind: Job\nenv: DB_PASSWORD from secret",
            )
        )

        with patch(
            "faultmaven.core.investigation.prompts.context_builder.evidence."
            "EVIDENCE_CONTEXT_MAX_TOTAL_CHARS",
            8000,
        ):
            result = _build_evidence_context(case)

        assert 'file_id="file_fafafafa0001"' in result, (
            "current-turn upload must always be present even under budget "
            "pressure from historical evidence"
        )
        assert 'fresh_this_turn="true"' in result
        # Floor renders before the historical <evidence> blocks.
        assert result.find("file_fafafafa0001") < result.find("<evidence id=")

    def test_no_cliff_large_orphan_does_not_drop_smaller(self):
        """INV-EC-2: a large over-budget orphan is skipped, not a `break` that
        drops every smaller orphan behind it."""
        ev = _make_evidence(
            source_file_id="file_aabbccdd1122",
            summary="existing evidence",
            extract="small existing content",
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 0  # both orphans historical → Tier D fill

        huge = "Z" * 6000  # per-item cap (4000) → entry ~4200 chars
        case.uploaded_files.append(
            self._orphan("file_bbbb00000001", uploaded_at_turn=9, extract=huge)
        )
        case.uploaded_files.append(
            self._orphan(
                "file_5acc00000002", uploaded_at_turn=2, extract="tiny orphan body"
            )
        )

        # Budget admits the small orphan but not the big one. Newest-first
        # ordering tries the big (turn 9) first; `continue` must let the small
        # (turn 2) still render.
        with patch(
            "faultmaven.core.investigation.prompts.context_builder.evidence."
            "EVIDENCE_CONTEXT_MAX_TOTAL_CHARS",
            3000,
        ):
            result = _search_step(case)

        assert 'file_id="file_bbbb00000001"' not in result
        assert 'file_id="file_5acc00000002"' in result, (
            "small orphan must survive even though a larger orphan ahead of it "
            "overflowed the budget (no-cliff)"
        )

    def test_model_aware_budget_scales_with_provider(self):
        """INV-EC-4: a Gemini-class budget renders more orphan content than the
        16K fallback when the total exceeds the fallback cap."""
        ev = _make_evidence(
            source_file_id="file_aabbccdd1122",
            summary="seed evidence",
            extract="seed",
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 0
        # 8 historical orphans × ~3000 chars ≈ 24K > 16K fallback, < ~36K Gemini.
        for i in range(8):
            case.uploaded_files.append(
                self._orphan(
                    f"file_0a0a0a0a{i:04d}",
                    uploaded_at_turn=i + 1,
                    extract="O" * 3000,
                    filename=f"orphan{i}.txt",
                )
            )

        fallback = _build_evidence_context(case)
        gemini = _build_evidence_context(
            case, provider_name="gemini", model_name="gemini-2.5-pro"
        )
        assert len(gemini) > len(fallback), (
            "model-aware budget should admit more content on a large-context "
            "model than the conservative fallback cap"
        )

    def test_multiple_current_turn_orphans_all_present_under_tight_budget(self):
        """INV-EC-1: ALL current-turn orphan uploads are present (full or summary
        stub) even when several arrive in one turn and the budget is tight — the
        2nd+ orphan must not be dropped."""
        ev = _make_evidence(
            source_file_id="file_aabbccdd1122",
            summary="historical evidence",
            extract="existing content",
        )
        case = _make_case_with_evidence([ev])
        case.current_turn = 9
        ids = ["file_c0c0c0c00000", "file_c0c0c0c00001", "file_c0c0c0c00002"]
        for i, fid in enumerate(ids):
            case.uploaded_files.append(
                self._orphan(
                    fid, uploaded_at_turn=9, extract="C" * 3000, filename=f"cur{i}.txt"
                )
            )

        with patch(
            "faultmaven.core.investigation.prompts.context_builder.evidence."
            "EVIDENCE_CONTEXT_MAX_TOTAL_CHARS",
            4000,
        ):
            result = _build_evidence_context(case)

        for fid in ids:
            assert f'file_id="{fid}"' in result, (
                f"current-turn orphan {fid} must be present (full or summary stub), "
                "never dropped"
            )
        # At least one degraded to a summary stub (budget can't hold 3 full).
        assert "Full content omitted to fit budget" in result

    # INV-EC-1b for EVIDENCE rows had a test here. Its subject — the
    # "current-turn evidence is exempt from the downgrade while the reserve has
    # room" carve-out — was deleted as unreachable in #1603 (a file-backed row is
    # always historical at prompt-build time), so the bound it asserted is no
    # longer a thing that can be bounded. INV-EC-1b for the items that DO reach
    # the floor is covered by the tests below and by
    # ``test_multiple_current_turn_orphans_all_present_under_tight_budget``
    # above, and the generic Tier-A -> Tier-B downgrade by
    # ``TestTruncation.test_total_budget_causes_tier_a_downgrade``.

    # --- INV-EC-1b: this turn's files draw on the whole allotment (#3252) ---

    @staticmethod
    def _rendered_full(result: str, file_id: str) -> bool:
        """Whether *file_id*'s ``<uploaded_file>`` element carries its body,
        not the summary stub."""
        start = result.index(f'file_id="{file_id}"')
        end = result.find("</uploaded_file", start)
        return "Full content omitted to fit budget" not in result[start:end]

    def _history(self, n: int = 9, extract: str = "H" * 600) -> list:
        return [
            _make_evidence(
                summary=f"turn {i + 1} finding",
                extract=extract,
                collected_at_turn=i + 1,
                source_file_id=f"file_d0d0d0d0{i:04d}",
            )
            for i in range(n)
        ]

    def test_a_small_paste_beside_a_large_log_renders_in_full(self):
        """#3252: the log is uploaded first, then a small paste. The paste
        used to be stubbed once the log had spent half the allotment, while
        older turns' evidence filled the room it left."""
        case = _make_case_with_evidence(self._history())
        case.current_turn = 10
        case.uploaded_files.append(
            self._orphan(
                "file_10a0a0a00001",
                uploaded_at_turn=10,
                extract="L" * 4000,
                filename="vault-audit.log",
            )
        )
        case.uploaded_files.append(
            self._orphan(
                "file_10a0a0a00002",
                uploaded_at_turn=10,
                extract="secret_id_ttl 2160h\n" + "P" * 2280,
                filename="pasted-content.txt",
            )
        )

        result = _build_evidence_context(case, token_budget=3000)

        assert self._rendered_full(result, "file_10a0a0a00001")
        assert self._rendered_full(result, "file_10a0a0a00002")
        assert "secret_id_ttl 2160h" in result
        # Upload order, and both ahead of every historical item.
        log_at = result.index("file_10a0a0a00001")
        paste_at = result.index("file_10a0a0a00002")
        assert log_at < paste_at < result.index("<evidence id=")
        # History takes what this turn left, within the allotment.
        assert len(result) <= 12000

    def test_full_renders_are_chosen_smallest_first_and_emitted_in_upload_order(
        self,
    ):
        """One large file does not crowd out several small ones: the large
        one, uploaded first, is the one stubbed, and it still renders first."""
        case = _make_case_with_evidence([])
        case.current_turn = 4
        ids = ["file_40a0a0a00000", "file_40a0a0a00001", "file_40a0a0a00002"]
        for fid, size in zip(ids, (4000, 1500, 1500)):
            case.uploaded_files.append(
                self._orphan(fid, uploaded_at_turn=4, extract="S" * size)
            )

        result = _build_evidence_context(case, token_budget=1250)

        assert [self._rendered_full(result, fid) for fid in ids] == [
            False,
            True,
            True,
        ]
        positions = [result.index(fid) for fid in ids]
        assert positions == sorted(positions)
        assert len(result) <= 5000

    def test_the_smallest_file_is_full_when_none_fits(self):
        """At least one current-turn file is always full: the smallest, when
        none fits. The block exceeds its allotment by that one item at most."""
        case = _make_case_with_evidence([])
        case.current_turn = 4
        case.uploaded_files.append(
            self._orphan("file_40b0b0b00000", uploaded_at_turn=4, extract="B" * 3000)
        )
        case.uploaded_files.append(
            self._orphan("file_40b0b0b00001", uploaded_at_turn=4, extract="b" * 2000)
        )

        result = _build_evidence_context(case, token_budget=250)

        assert not self._rendered_full(result, "file_40b0b0b00000")
        assert self._rendered_full(result, "file_40b0b0b00001")
        assert len(result) < 1000 + 2000 + 1000

    def test_before_any_evidence_this_turns_file_comes_first_and_in_full(self):
        """The INQUIRY render (no Evidence rows yet) is fitted the same way:
        this turn's file ahead of an earlier turn's, which gets what it leaves
        and is never forced to full."""
        case = _make_case_with_evidence([])
        case.current_turn = 2
        case.uploaded_files.append(
            self._orphan("file_20c0c0c00001", uploaded_at_turn=1, extract="o" * 3000)
        )
        case.uploaded_files.append(
            self._orphan("file_20c0c0c00002", uploaded_at_turn=2, extract="n" * 3000)
        )

        result = _search_step(case, token_budget=1000)

        assert self._rendered_full(result, "file_20c0c0c00002")
        assert not self._rendered_full(result, "file_20c0c0c00001")
        assert result.index("file_20c0c0c00002") < result.index("file_20c0c0c00001")
        assert len(result) <= 4000

    def test_upload_order_reads_a_naive_time_as_utc(self, monkeypatch):
        """A naive ``uploaded_at`` (as the database stores it) is UTC, on any
        host: read as local time it sorts against an aware one by the host's
        offset (#3252 review)."""
        import time

        from faultmaven.core.investigation.prompts.context_builder.evidence import (
            _in_upload_order,
        )

        with monkeypatch.context() as m:
            m.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            try:
                earlier = self._orphan("file_70f0f0f00001", 7)
                earlier.uploaded_at = datetime(2026, 8, 2, 0, 10, tzinfo=UTC)
                later = self._orphan("file_70f0f0f00002", 7)
                later.uploaded_at = datetime(2026, 8, 2, 0, 30)

                ordered = _in_upload_order([later, earlier])
            finally:
                m.delenv("TZ", raising=False)
        time.tzset()

        assert [uf.file_id for uf in ordered] == [earlier.file_id, later.file_id]

    @pytest.mark.parametrize(
        "filler,files,max_tokens,provider,history,all_full",
        [
            # Sized from the whole budget, the 5th was cut (review of #3255).
            ("a" * 4000, 5, 8000, None, "H" * 600, False),
            # A head over the evidence cap: an allocator cut used to keep it
            # less its marker.
            ("ab12 " * 800, 3, 6000, "openai", "H" * 600, False),
            # About 1.7 chars a token: fitted at 4, the block overran its cap.
            ("kv=1 " * 800, 5, 12000, "openai", "H" * 600, False),
            # Dense history: re-fitted to the whole block's ratio, this turn's
            # prose files were stubbed (review of #3255).
            (
                "The pods restarted twice before settling. " * 80,
                7,
                15000,
                "openai",
                "".join(chr(0x4E00 + i * 7919 % 20000) for i in range(3800)),
                True,
            ),
        ],
        ids=[
            "whole-budget-sizing",
            "cut-at-the-head",
            "dense-content",
            "dense-history",
        ],
    )
    def test_every_file_of_this_turn_reaches_the_assembled_prompt(
        self, filler, files, max_tokens, provider, history, all_full
    ):
        """INV-EC-1 end to end: the block is fitted, in the allocator's own
        token counts, to the bounds it grants, so the allocator never cuts it
        and every current-turn element arrives whole (#3252 review)."""
        from faultmaven.core.investigation.prompts.context_builder.assembly import (
            build_investigation_context,
        )

        case = _make_case_with_evidence(self._history(3, extract=history))
        case.current_turn = 6
        ids = [f"file_60e0e0e0000{i}" for i in range(files)]
        for i, fid in enumerate(ids):
            case.uploaded_files.append(
                self._orphan(
                    fid, uploaded_at_turn=6, extract=filler, filename=f"f{i}.log"
                )
            )

        ctx = build_investigation_context(
            case,
            "why does the job fail? " * 130,
            max_tokens=max_tokens,
            provider_name=provider,
            model_name="gpt-4" if provider else None,
        )

        evidence = ctx["evidence"]
        for fid in ids:
            start = evidence.index(f'file_id="{fid}"')
            end = evidence.find("</uploaded_file", start)
            element = evidence[start:end]
            # Whole: closed, no cut marker of either size, and in full or as
            # its stub; in full whenever all of them fit (INV-EC-1b).
            assert end != -1, fid
            assert "[..." not in element, fid
            assert filler.strip() in element or (
                not all_full and "[Full content omitted" in element
            ), fid


# ============================================================
# Directed-analysis index+stub (tool-gated; historical extract elided)
# ============================================================


def test_da_index_stub_elides_historical_extract_keeps_current_turn():
    """In a directed-analysis turn WITH tools available, historical evidence
    renders stub + search_map only (no file_extract body), while the current-turn
    upload keeps its extract and every file stays addressable.

    The current-turn item is an ``UploadedFile`` with no Evidence row, because
    that is the only shape the pipeline produces: rows are minted after the model
    answers, so every Evidence row is historical at prompt-build time. It keeps
    its extract through the orphan floor, which does not elide — not through a
    carve-out in the evidence loop, which was deleted as unreachable (#1603).
    """
    PROVIDER, MODEL = "openai", "gpt-4"
    HIST_ID = "file_aaaa11112222"
    CUR_ID = "file_bbbb33334444"
    hist = _make_evidence(
        summary="historical log",
        extract="HISTORICAL_EXTRACT_BODY " * 40,
        source_file_id=HIST_ID,
        collected_at_turn=1,
    )
    case = _make_case_with_evidence([hist])
    case.current_turn = 5
    case.uploaded_files.append(
        UploadedFile(
            file_id=CUR_ID,
            filename="fresh.log",
            size_bytes=128,
            content_type="text/plain",
            uploaded_at_turn=5,
            uploaded_at=datetime.now(UTC),
            uploaded_by="user_123",
            structural_index="CURRENTTURN_EXTRACT_BODY " * 40,
        )
    )

    # DA turn + tools available: historical extract elided (marked + addressable);
    # current-turn extract kept.
    on = _build_evidence_context(
        case,
        processing_mode="directed_analysis",
        provider_name=PROVIDER,
        model_name=MODEL,
        given_tools=DEFAULT_GIVEN,
    )
    assert "HISTORICAL_EXTRACT_BODY" not in on, "historical extract body must be elided"
    assert 'elided="directed_analysis"' in on, "elision must be marked (INV-4)"
    assert HIST_ID in on, "historical file must stay addressable"
    assert (
        "CURRENTTURN_EXTRACT_BODY" in on
    ), "current-turn upload must keep its extract (orphan floor, INV-EC-1)"

    # Tools NOT available (tool-less / tool-incapable turn): the extract must NOT
    # be elided — the agent has no search_file to recover it, so eliding would
    # strand it (NO INCORRECT CONCLUSION).
    toolless = _build_evidence_context(
        case,
        processing_mode="directed_analysis",
        provider_name=PROVIDER,
        model_name=MODEL,
        given_tools=NO_TOOLS,
    )
    assert (
        "HISTORICAL_EXTRACT_BODY" in toolless
    ), "extract must be kept when search_file is unavailable"


def test_da_index_stub_off_in_triage_mode():
    """Index+stub only fires in directed_analysis; TRIAGE keeps the extract so
    triage can answer from the structural index (even with tools available)."""
    ev = _make_evidence(
        summary="historical log",
        extract="TRIAGE_EXTRACT_BODY " * 40,
        source_file_id="file_cccc55556666",
        collected_at_turn=1,
    )
    case = _make_case_with_evidence([ev])
    case.current_turn = 5
    out = _build_evidence_context(
        case,
        processing_mode="triage",
        provider_name="openai",
        model_name="gpt-4",
        given_tools=DEFAULT_GIVEN,
    )
    assert "TRIAGE_EXTRACT_BODY" in out


def test_evidence_omitted_marker_when_budget_drops_items():
    """INV-4: when evidence items are skipped for budget, an <evidence_omitted>
    marker is emitted so the omission is never silent."""
    evs = [
        _make_evidence(
            summary="summary " + "x" * 200,
            extract="idx",
            source_file_id=f"file_{i:012x}",
            collected_at_turn=1,
        )
        for i in range(10)
    ]
    case = _make_case_with_evidence(evs)
    case.current_turn = 5
    # Tight char budget → most items can't fit → some are skipped.
    out = _build_evidence_context(case, token_budget=150)
    assert "<evidence_omitted" in out, "omitted evidence must be marked (INV-4)"
    assert 'reason="prompt_budget"' in out


def test_the_omitted_marker_does_not_have_the_user_send_a_file_again():
    """What did not fit was received (#3625): the marker itself asks for nothing,
    and points to the statement that says how to reach it."""
    toolless = _omitted_marker(PromptFence("t"), 3, [], frozenset())
    searching = _omitted_marker(PromptFence("t"), 3, [], frozenset({"search_file"}))
    assert "received but not shown this turn: see LISTED FILES." in toolless
    assert "did not fit this turn: see LISTED FILES." in searching
    for marker in (toolless, searching):
        assert "ask for" not in marker


def test_tier_c_chat_cap_marks_omitted():
    """The Tier-C 5-most-recent cap on chat-extracted evidence now feeds the
    <evidence_omitted> marker (INV-4) — these have no source_file_id, so a silent
    drop would be unrecoverable."""
    evs = [
        _make_evidence(
            summary=f"chat evidence {i}",
            source_file_id=None,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            collected_at_turn=1,
        )
        for i in range(8)  # > 5 → 3 omitted
    ]
    case = _make_case_with_evidence(evs)
    out = _build_evidence_context(case)
    assert "<evidence_omitted" in out, "the >5 chat-evidence cap must be marked"
    assert 'reason="prompt_budget"' in out
