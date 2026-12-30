"""Worker slots shared between enterprises first, then between an enterprise's
people (Principle 14, *Between enterprises*).

Under ``TENANT_PROVIDER=multi`` ``admission_principal`` keys a job
``(enterprise, (user, requester))``; anywhere else the key is the user's, as
``test_admission_requester_2852`` pins it. ``FairSlots`` applies one rule to
both.
"""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace

import pytest

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import (
    NO_ENTERPRISE,
    bind_admission_requester,
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.infrastructure.worker_process import admission_principal
from faultmaven.modules.knowledge.domain.services import runbook_gate
from faultmaven.providers.tenancy import factory as tenancy_factory
from tests.unit.infrastructure.test_admission_requester_2852 import (
    ACCOUNT,
    REQUESTER,
    SITES,
    _Pool,
    _replay,
    keys,  # noqa: F401 - a fixture
)
from tests.unit.infrastructure.test_fair_slots_2645 import _settle

pytestmark = [pytest.mark.unit]

ACME, GLOBEX = "ent-acme", "ent-globex"


@pytest.fixture(autouse=True)
def _context():
    before = get_current_enterprise_id()
    bind_admission_requester(None)
    yield
    bind_admission_requester(None)
    set_current_enterprise_id(before)


@pytest.fixture
def multi(monkeypatch):
    monkeypatch.setattr(
        tenancy_factory,
        "requested_tenant_provider",
        lambda: tenancy_factory.BUILTIN_MULTI,
    )


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------


def test_the_key_is_the_enterprise_then_the_person(multi):
    set_current_enterprise_id(ACME)
    assert admission_principal("ann") == (ACME, ("ann", None))
    bind_admission_requester(ACCOUNT, REQUESTER)
    assert admission_principal(ACCOUNT) == (ACME, (ACCOUNT, REQUESTER))
    # Bound for another account: not this principal's requester.
    assert admission_principal("ann") == (ACME, ("ann", None))


def test_a_user_id_holding_a_colon_is_kept_whole(multi):
    set_current_enterprise_id(ACME)
    bind_admission_requester("a", "b")
    assert admission_principal("a:b") != admission_principal("a")
    assert admission_principal("a:b") == (ACME, ("a:b", None))


@pytest.mark.parametrize("enterprise", [STANDALONE_ENTERPRISE_ID, ""])
def test_work_with_no_usable_enterprise_shares_one_key(multi, enterprise):
    set_current_enterprise_id(enterprise)
    system = runbook_gate.SYSTEM_GATE_PRINCIPAL
    assert admission_principal("ann") == (NO_ENTERPRISE, ("ann", None))
    assert admission_principal(system) == (NO_ENTERPRISE, (system, None))


@pytest.mark.parametrize("enterprise", [STANDALONE_ENTERPRISE_ID, "", ACME])
def test_a_single_tenant_deployment_keys_by_user(monkeypatch, enterprise):
    monkeypatch.setattr(
        tenancy_factory,
        "requested_tenant_provider",
        lambda: tenancy_factory.BUILTIN_SINGLE,
    )
    set_current_enterprise_id(enterprise)
    assert admission_principal("ann") == ("ann", None)
    bind_admission_requester(ACCOUNT, REQUESTER)
    assert admission_principal(ACCOUNT) == (ACCOUNT, REQUESTER)


# ---------------------------------------------------------------------------
# What the rule gives, with that key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("count", [2, 3, 4])
async def test_an_enterprise_leaves_a_slot_for_another(count):
    pool = _Pool(count)
    for job in range(6):
        pool.submit(job, ACME, (f"user-{job}", None))
    await _settle()
    assert len(pool.concurrent(ACME)) == count - 1
    pool.submit(6, GLOBEX, ("gia", None))
    await _settle()
    assert pool.concurrent(GLOBEX) == [("gia", None)]


async def test_two_colleagues_run_one_at_a_time_on_two_slots():
    pool = _Pool(2)
    pool.submit(0, ACME, ("ann", None))
    pool.submit(1, ACME, ("bob", None))
    await _settle()
    assert pool.concurrent(ACME) == [("ann", None)]
    pool.finish(ACME)
    await _settle()
    assert pool.concurrent(ACME) == [("bob", None)]


async def test_a_colleague_gets_the_next_slot_a_batch_frees():
    """The stated consequence on a larger pool: the batch holds all the
    enterprise may use, and the colleague is served before its next job."""
    pool = _Pool(4)
    for job in range(6):
        pool.submit(job, ACME, ("ann", None))
    await _settle()
    pool.submit(6, ACME, ("bob", None))
    await _settle()
    assert pool.concurrent(ACME) == [("ann", None)] * 3
    pool.finish(ACME)
    await _settle()
    assert pool.concurrent(ACME) == [("ann", None)] * 2 + [("bob", None)]


async def test_a_slack_requester_and_a_colleague_take_turns():
    pool, ann, named = _Pool(2), ("ann", None), (ACCOUNT, REQUESTER)
    for job, person in enumerate([named] * 3 + [ann] * 3):
        pool.submit(job, ACME, person)
    await _settle()
    while pool.running.get(ACME):
        pool.finish(ACME)
        await _settle()
    assert [pool.who[job] for _, job in pool.grants] == [named, ann] * 3


@pytest.mark.parametrize("count", [2, 3, 4])
async def test_who_asks_changes_no_other_enterprises_turn(count):
    """Replayed with and without the people, every enterprise is granted at the
    same steps; only which of its own jobs runs changes."""
    people = [("ann", None), ("bob", None), (ACCOUNT, "r1"), (ACCOUNT, "r2")]
    permuted = False
    for seed in range(5):
        rng, schedule = random.Random(seed), []
        for _ in range(120):
            op = "submit" if rng.random() < 0.55 else "finish"
            schedule.append((op, rng.choice([ACME, GLOBEX, "e3"]), rng.choice(people)))
        named = await _replay(count, schedule, True)
        erased = await _replay(count, schedule, False)
        assert [e for e, _ in named] == [e for e, _ in erased], (count, seed)
        permuted |= named != erased
    if count > 2:
        assert permuted, "no schedule exercised the order of people"


# ---------------------------------------------------------------------------
# Every worker, and work a request starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("site", sorted(SITES))
async def test_each_worker_is_admitted_under_the_enterprise(
    site, multi, keys, monkeypatch, tmp_path  # noqa: F811 - the fixture
):
    set_current_enterprise_id(ACME)
    await SITES[site](monkeypatch, tmp_path)
    expected = (ACME, (ACCOUNT, None))
    assert keys == {"acquired": [expected], "released": [expected]}


async def test_a_conversion_a_turn_starts_keeps_its_enterprise(
    multi, keys  # noqa: F811 - the fixture
):
    """The task outlives the request and is admitted as the case's creator,
    under the enterprise the request was bound to."""
    from faultmaven.core.investigation.milestone_engine.runbook_creation import (
        RunbookCreator,
    )

    async def convert_from_case(*, request, user_id, enterprise_id):
        await runbook_gate.avalidate_and_score("# Runbook", principal=user_id)

    creator = RunbookCreator(
        case_locks={"case-1": asyncio.Lock()},
        deps=SimpleNamespace(
            repository=SimpleNamespace(get=lambda _case_id: asyncio.sleep(0))
        ),
    )
    committed = asyncio.get_running_loop().create_future()
    set_current_enterprise_id(ACME)
    task = asyncio.create_task(
        creator._run_runbook_conversion(
            SimpleNamespace(convert_from_case=convert_from_case),
            SimpleNamespace(case_id="case-1"),
            "the-creator",
            ACME,
            committed=committed,
        )
    )
    set_current_enterprise_id(GLOBEX)  # the next request on this task
    committed.set_result(None)
    await task
    expected = (ACME, ("the-creator", None))
    assert keys == {"acquired": [expected], "released": [expected]}
