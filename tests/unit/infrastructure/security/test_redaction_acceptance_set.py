"""The redaction acceptance set and its harness (plan 7 stage A).

The set itself is scored by ``python -m tests.eval.redaction_acceptance.score``,
not here: these tests pin that the committed rows are well formed and fit to
publish (D5), and that every judge in the harness can fail. Each harness check
runs once on an engine built to break it (its positive control) and once on
one that keeps it.
"""

from __future__ import annotations

import getpass
import json
import re

import pytest

from tests.eval.redaction_acceptance import (
    bounds,
    differential,
    floors,
    properties,
    rowset,
    score,
)
from tests.eval.redaction_acceptance.engines import Engine
from tests.eval.redaction_acceptance.styles import STYLES, apply

pytestmark = pytest.mark.unit

RULINGS: set[str] = set()  # every ruling was made on 2026-12-20; only limits remain


@pytest.fixture(scope="module")
def committed() -> list[rowset.Row]:
    return rowset.load(rowset.COMMITTED_TIERS)


def test_every_committed_tier_is_present_and_well_formed(committed):
    tiers = {r.tier for r in committed}
    assert tiers == set(rowset.COMMITTED_TIERS)
    assert rowset.validate(committed) == []


def test_the_blind_set_meets_its_floor_size_with_negatives_weighted(committed):
    blind = [r for r in committed if r.tier == "blind"]
    negatives = [r for r in blind if not r.secrets]
    held = rowset.held_ids().get("blind", set())
    assert len(blind) + len(held) >= 500  # held-local rows are still the set's
    assert 0.4 <= len(negatives) / len(blind) <= 0.6


def test_every_tag_names_a_known_ruling_or_a_limit_and_says_why(committed):
    for r in committed:
        if r.tag is None:
            continue
        assert r.tag.get("why"), r.id
        if "ruling" in r.tag:
            assert r.tag["ruling"] in RULINGS, (r.id, r.tag["ruling"])


def test_no_local_tier_is_in_the_tree():
    """D5: stored, turn and planted rows hold real pastes and stay local."""
    names = {p.name.split(".")[0] for p in rowset.ROWS_DIR.glob("*.jsonl")}
    assert names.isdisjoint(rowset.LOCAL_TIERS)
    for r in rowset.load(rowset.COMMITTED_TIERS):
        assert r.tier in rowset.COMMITTED_TIERS


#: A dotted name ending in a public top-level domain; reserved and in-cluster
#: names (``.example``, ``.internal``, ``.local``, ``.svc.``) never need listing.
#: ``.sh`` is left out: in these rows it names scripts, not hosts.
_HOST = re.compile(
    r"(?<![\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|ai|dev|co|cloud|app"
    r"|eu|us|de|uk|me|xyz|tech|info|biz|so|gg|to|fr|nl|jp|in|au|ca|ch|se|no|fi|pl|es"
    r"|it|br|ru|cn|tv|ly|site|online|systems|services|global|company)(?![\w-]|\.[a-z])"
)
#: The public services a committed row may name.
_PUBLIC = re.compile(
    r"(?:^|\.)(?:example\.(?:com|net|org)|github\.com|githubusercontent\.com|gitlab\.com|bitbucket\.org|"
    r"amazonaws\.com|google\.com|googleapis\.com|gserviceaccount\.com|slack\.com|discord\.com|"
    r"docker\.io|ghcr\.io|quay\.io|gcr\.io|k8s\.io|kubernetes\.io|argoproj\.io|bitnami\.com|"
    r"external-secrets\.io|medium\.com|mongodb\.net|sentry\.io|openai\.com|anthropic\.com|"
    r"sendgrid\.net|stripe\.com|npmjs\.org|pypi\.org|acme\.(?:io|com)|java\.io|javax\.net|"
    r"grafana\.com|prometheus\.io|helm\.sh|azurecr\.io|cloudflare\.com|atlassian\.net|"
    r"herokuapp\.com|azure\.com|windows\.net|faultmaven\.ai|datadoghq\.eu|sqlalche\.me)$"
)


def test_committed_rows_carry_no_private_detail(committed):
    """D5's pre-commit check, kept: not the home of the user running the
    tests (rows name synthetic people's homes), no sibling repository but the
    public ones, and no host but a listed public service."""
    user = getpass.getuser()
    own_home = (
        re.compile(rf"/home/{re.escape(user)}\b")
        if user not in {"app", "runner", "root", "user"}
        else None
    )
    public_repos = {
        "faultmaven",
        "faultmaven-copilot",
        "faultmaven-dashboard",
        "faultmaven-slack-agent",
        "faultmaven-website",
    }
    for r in committed:
        assert not (own_home and own_home.search(r.text)), r.id
        for repo in re.findall(r"\bfaultmaven-[a-z][\w-]*", r.text):
            assert repo in public_repos, (r.id, repo)
        for m in _HOST.finditer(r.text.lower()):
            assert _PUBLIC.search(m.group(0)), (r.id, m.group(0))


# --- the harness can fail ------------------------------------------------------


def _engine(find, name="toy") -> Engine:
    def redact(text, mark):
        return apply(text, find(text), mark)

    return Engine(name, find, redact)


def _keyed(text):
    """Covers the value after ``password=`` up to a blank: idempotent."""
    return [
        (m.start(1), m.end(1), "PASSWORD")
        for m in re.finditer(r"password=(?!<|\[)(\S+)", text)
    ]


def _rereads(text):
    """Reads the value and the next word, its own mark included: each pass
    takes one more word, in every style."""
    return [
        (m.start(1), m.end(1), "PASSWORD")
        for m in re.finditer(r"password=(\S+ \S+)", text)
    ]


def _row(text, secret, clear=(), kind="leak"):
    spans = lambda subs: [
        [text.index(s), text.index(s) + len(s)] for s in subs
    ]  # noqa: E731
    return rowset.Row(
        id="t",
        tier="issue",
        consumer="grammar",
        kind=kind,
        text=text,
        secrets=spans(secret),
        clear=spans(clear),
    )


def test_a_row_fails_on_a_leak_and_on_an_over_read():
    row = _row("password=hunter2 user=bob", ["hunter2"], ["bob"])
    assert score.score_grammar(_engine(_keyed), row)["ok"] is True
    assert score.score_grammar(_engine(lambda t: []), row)["ok"] is False
    everything = _engine(lambda t: [(0, len(t), "SECRET")])
    assert score.score_grammar(everything, row)["ok"] is False


def test_idempotency_is_judged_in_all_six_styles():
    cases = [("t", "password=hunter2 a b c")]
    assert properties.idempotent(_engine(_keyed), cases) == []
    failing = {f[2] for f in properties.idempotent(_engine(_rereads), cases)}
    assert failing == set(STYLES)


def test_an_atom_in_key_position_is_caught():
    reads_any_key = _engine(
        lambda t: [
            (m.start(1), m.end(1), "X")
            for m in re.finditer(r"(?:[>\]]|\w)[\"']?\s*[:=]\s*\"?([\w-]+)", t)
        ]
    )
    assert properties.atom_never_key(reads_any_key)
    assert properties.atom_never_key(_engine(_keyed)) == []


def test_ownership_invariance_is_caught():
    """An engine whose decision on a line depends on whether a neighbour is
    already redacted fails; one that reads each line alone passes."""

    def neighbour_sensitive(text):
        if "<" in text or "[" in text:
            return []
        return _keyed(text)

    cases = [("t", "a=1\nb=2\npassword=hunter2\nc=3\n")]
    assert properties.ownership_redacted_neighbour(_engine(neighbour_sensitive), cases)
    assert properties.ownership_redacted_neighbour(_engine(_keyed), cases) == []


def test_the_differential_needs_a_signed_reason_for_every_loss(tmp_path):
    rows = [_row("password=hunter2", ["hunter2"])]
    out = differential.run(
        _engine(_keyed, "main"), _engine(lambda t: [], "cand"), rows, []
    )
    assert out["unexplained_loss_rows"] == 1 and out["unexplained_regression_rows"] == 1
    reasons = tmp_path / "r.jsonl"
    reasons.write_text(
        json.dumps(
            dict(row="t", kind="loss", text="hunter2", reason="ruled", signed="owner")
        )
        + "\n"
        + json.dumps(dict(row="t", kind="regression", reason="ruled", signed="owner"))
        + "\n"
    )
    out = differential.run(
        _engine(_keyed, "main"),
        _engine(lambda t: [], "cand"),
        rows,
        differential.read_reasons(reasons),
    )
    assert out["passes"] and out["stale_reasons"] == []
    reasons.write_text(
        json.dumps(
            dict(row="t", kind="loss", text="hunter2", reason="ruled", signed="")
        )
        + "\n"
    )
    with pytest.raises(ValueError):
        differential.read_reasons(reasons)


def test_the_floors_fail_closed_on_missing_measurements_and_absent_tiers():
    """A row the engine timed out on counts as the worst case, and a tier
    asked for that loaded nothing fails (stage-A review, finding 2)."""
    blind = [
        rowset.Row(
            id=f"b{i}",
            tier="blind",
            consumer="grammar",
            kind="leak",
            text="x",
            secrets=[[0, 1]] if i % 2 else [],
            clear=[],
        )
        for i in range(600)
    ]
    timed_out = [dict(id=r.id, ok=False, why="timeout") for r in blind]
    out = floors.check(blind, timed_out, ("blind", "planted"))
    assert out["blind"]["holds"] is False and out["blind"]["positive_redacted"] == 0.0
    assert out["tier:planted"]["holds"] is False
    assert floors.check([], [], ())["idempotency"]["holds"] is False


def test_the_idempotency_floor_counts_held_out_rows():
    row = _row("password=hunter2", ["hunter2"])
    row.tag = {"ruling": "R1", "why": "x"}
    out = floors.check([row], [dict(id="t", ok=True, styles=["bare"])])
    assert out["idempotency"]["holds"] is False


def test_a_timed_out_or_raising_engine_fails_its_row():
    def boom(text):
        raise RuntimeError("x")

    result = score.score_grammar(_engine(boom), _row("password=hunter2", ["hunter2"]))
    assert result["ok"] is False and result["leaked"] and result["any_span"]


def test_a_reason_cannot_excuse_every_row():
    with pytest.raises(ValueError):
        differential.Reason("*", "loss", "x", "owner", "hunter2")
    with pytest.raises(ValueError):
        differential.Reason("C-1980-*", "loss", "x", "owner")
    assert differential.Reason("C-1980-*", "loss", "x", "owner", "hunter2").covers(
        "C-1980-7", "loss", "hunter2"
    )


def test_cap_stability_is_judged_for_an_engine_that_takes_a_cap():
    """An engine whose capped output re-reads its own marks fails; the stage-A
    review found the property could not see any engine's cap."""

    def capped(text, cap):
        return _rereads(text)

    engine = _engine(_keyed)
    engine.find_capped = capped
    assert properties.cap_stable(engine, [("t", "password=hunter2 a b c")])
    engine.find_capped = lambda text, cap: _keyed(text)
    assert properties.cap_stable(engine, [("t", "password=hunter2 a b c")]) == []


def test_bounds_judge_a_reported_step_count():
    """A counter that grows faster than its input is superlinear; bounds also
    times every engine (``bounds.run`` calls ``measure_growth`` first)."""
    assert (
        bounds._steps_growth(lambda t: len(t) ** 2, lambda n: "a" * n, 64)[0]
        == "superlinear"
    )
    assert bounds._steps_growth(len, lambda n: "a" * n, 64)[0] == "linear"


def test_held_local_rows_are_listed_not_committed_and_fail_closed_when_absent(
    committed,
):
    """A row held out of the repository (push protection) is listed by id,
    never also committed, and a floor run without the local directory fails
    its tier instead of scoring a smaller set."""
    held = rowset.held_ids()
    ids = {r.id for r in committed}
    assert all(not (tier_ids & ids) for tier_ids in held.values())
    if held.get("blind"):
        blind = [r for r in committed if r.tier == "blind"]
        results = [dict(id=r.id, ok=True) for r in blind]
        out = floors.check(blind, results, ("blind",))
        assert out["tier:blind:held"]["holds"] is False


def test_a_step_count_rising_from_zero_is_superlinear():
    """A counter that reads 0 at the small size and then grows cannot pass as
    linear by dividing by nothing."""
    quadratic_late = lambda t: 0 if len(t) < 100 else len(t) ** 2  # noqa: E731
    assert (
        bounds._steps_growth(quadratic_late, lambda n: "a" * n, 64)[0] == "superlinear"
    )


def test_an_engine_cannot_swallow_the_row_timeout():
    """The scorer's timeout is not an ``Exception``: an engine that catches
    every exception around its readers still fails the row on timeout."""

    def swallowing(text):
        try:
            raise score._Timeout()
        except Exception:  # what a careless candidate does
            return []

    result = score.score_grammar(
        _engine(swallowing), _row("password=hunter22", "hunter22")
    )
    assert result["ok"] is False and "timeout" in result["why"]


def test_a_named_covering_test_that_does_not_exist_blocks_the_fixed_floor():
    row = rowset.Row(
        id="w",
        tier="issue",
        consumer="C1",
        kind="wiring",
        text="",
        secrets=[],
        clear=[],
        extra={"existing_test": "tests/unit/no_such_test_file.py::test_gone"},
    )
    out = floors.check([row], [dict(id="w", ok=None, why="kind wiring")], ("issue",))
    assert out["fixed_all_pass"]["holds"] is False
    row.extra["existing_test"] = (
        "tests/unit/infrastructure/security/test_redaction_acceptance_set.py"
    )
    out = floors.check([row], [dict(id="w", ok=None, why="kind wiring")], ("issue",))
    assert out["fixed_all_pass"]["holds"] is True  # a test that exists excuses it


def test_linear_work_after_an_idle_small_size_is_linear():
    counts = iter([0, 40, 160, 640])
    assert (
        bounds._steps_growth(lambda t: next(counts), lambda n: "a" * n, 64)[0]
        == "linear"
    )


def test_a_rise_from_zero_steps_to_a_constant_is_linear():
    assert (
        bounds._steps_growth(lambda t: int(len(t) > 64), lambda n: "a" * n, 64)[0]
        == "linear"
    )


def test_judges_refuse_unknown_properties_and_incomplete_sets():
    with pytest.raises(ValueError):
        properties.run(_engine(lambda t: []), [("c", "x")], {"cap_stabel"})
    assert "tier 'issue' loaded no rows" in rowset.incomplete([], ("issue",))
