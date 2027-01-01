"""An operator erases a personal tenant, and everything of it is gone (#3569).

The command and the passes over the stores of a composed container, with the records
in the loopback bucket of ``test_deletion_records.py``: on SQLite, and on PostgreSQL
(CI's postgres job) as a role that row security applies to. Only the traces and the
identity provider are doubles.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert
from sqlalchemy.exc import DBAPIError

from faultmaven.cli import erase_tenant as cli
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.exceptions import ConflictError
from faultmaven.infrastructure.deletion_records.base import BeforeStart
from faultmaven.infrastructure.deletion_records.marked import count_marked_enterprises
from faultmaven.infrastructure.knowledge.knowledge_vector_store import KB_COLLECTION
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.user_repository import (
    PostgreSQLUserRepository,
    SessionlessUserRepository,
    User,
)
from faultmaven.infrastructure.tasks import erase_tenants as module
from faultmaven.infrastructure.tasks.erase_tenants import (
    Erasers,
    close_tenants,
    erase_tenants,
)
from faultmaven.infrastructure.tasks.finish_deletes import finish_deletes
from faultmaven.infrastructure.tasks.replay_deletes import replay_deletes
from faultmaven.modules.auth.domain.personal_tenant import (
    personal_enterprise_slug,
    personal_tenant_key,
)
from faultmaven.modules.auth.infrastructure.repositories.sso_personal_enterprise_repository import (  # noqa: E501
    SessionlessSSOPersonalEnterpriseRepository,
)
from tests.conftest import RecordingIdP, RecordingRevoker
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import (  # noqa: F401 - fixtures
    _POSTGRESQL,
    _REQUIRES_BOTO3,
    _record,
    bucket,
    db,
)
from tests.integration.test_finish_deletes_3566 import composed, here  # noqa: F401
from tests.utils import DEFAULT_TEST_ENTERPRISE_ID

pytestmark = [pytest.mark.integration, pytest.mark.security]

IN_OBJECTS = pytest.mark.parametrize(
    "here", [pytest.param("object", marks=_REQUIRES_BOTO3)], indirect=True
)
ON_POSTGRESQL = pytest.mark.parametrize("db", [_POSTGRESQL], indirect=True)


class _IdP(RecordingIdP):
    """With the person's user."""

    def __init__(self):
        super().__init__()
        self.users = set()

    def delete_user(self, *, provider_user_id):
        assert isinstance(provider_user_id, str) and provider_user_id
        self.users.discard(provider_user_id)


class _Traces:
    def __init__(self):
        self.of = {}

    async def erase_enterprise(self, enterprise_id):
        """As the backend does, which compares ids without case."""
        alike = [id for id in self.of if id.lower() == enterprise_id.lower()]
        return sum(self.of.pop(id) for id in alike)


class _World:
    """One person's tenant ``id`` beside a ``neighbour``, whose document every tenant
    reads. ``database`` and ``stores`` fill each as a backup of it would."""

    def __init__(self, here, container):  # noqa: F811
        self.here, self.records = here, here.records
        self.id, self.neighbour = here.enterprises
        self.subject = f"user_{uuid4().hex[:12]}"
        self.email = f"{self.subject}@gmail.com"
        self.slug = personal_enterprise_slug(
            personal_tenant_key("workos", self.subject)
        )
        self.account = here.creators[self.id]
        self.idp, self.traces, self.revoker = _IdP(), _Traces(), RecordingRevoker()
        store = container.get_service
        self.redis = store("redis_client")
        self.erasers = Erasers(
            records=here.records,
            deletes={"case": here.service, "document": here.knowledge},
            traces=self.traces,
            vectors=store("knowledge_vector_store"),
            files=store("file_storage_service"),
            sessions=store("session_store"),
            provider=self.idp,
        )
        self.kept = {
            f"{e}-{k}": f"{k}_{uuid4().hex[:8]}"
            for e in here.enterprises
            for k in ("case", "item")
        }

    async def add(self, name, ids, **fixed):
        row = self.here.world.row(name, ids, **fixed)
        await self.here.world.run(insert(_TABLES[name]).values(row))
        return row

    async def database(self):
        here = self.here
        await self.no_row()
        # The tombstone that a finished delete leaves, which lapses by itself.
        await self.redis.delete(*await self.redis.keys("case-deleting:*"), "none")
        when = datetime.now(timezone.utc) - timedelta(days=9)
        ids = {"enterprise_id": self.id}
        await self.add("enterprises", ids, slug=self.slug, created_at=when)
        await self.person()
        organization = {"provider": "workos", "provider_org_id": f"org-{self.id}"}
        await self.add("sso_org_mappings", ids, **organization)
        personal = {**organization, "subject": self.subject}
        await self.add("sso_personal_enterprises", ids, **personal)
        await self.contents(self.id)

    async def no_row(self):
        """The tenant is not in the database."""
        for name in ("conversion_jobs", "cases", "enterprises"):
            gone = delete(_TABLES[name]).where(_TABLES[name].c.enterprise_id == self.id)
            set_current_enterprise_id(self.id)
            async with get_db_session() as session:
                await session.execute(gone)

    async def person(self):
        ids = {"enterprise_id": self.id}
        who = {"user_id": self.account, "email": self.email}
        sso = {"sso_provider": "workos", "sso_provider_id": self.subject}
        await self.add("users", ids, **who, **sso)

    async def contents(self, enterprise):
        """A case with an archive's row, a document, a conversion with its source, an
        organization, a team, and an audit row."""
        user = self.here.creators[enterprise]
        own = {"enterprise_id": enterprise, "user_id": user}
        case, item = [self.kept[f"{enterprise}-{k}"] for k in ("case", "item")]
        scope = "global" if enterprise == self.neighbour else "personal"
        ids = dict(own)
        await self.add("organizations", ids)
        await self.add("cases", ids, case_id=case)
        await self.add("case_archives", ids, case_id=case)
        document = {"item_id": item, "scope": scope, "organization_id": None}
        await self.add("knowledge_items", ids, **document)
        await self.add("uploaded_files", ids, upload_source="conversion_source")
        job = {"scope": "personal", "source_type": "document"}
        await self.add("conversion_jobs", ids, **job)
        await self.add("conversion_drafts", ids, knowledge_item_id=None)
        await self.add("teams", ids)
        await self.add("user_audit_log", dict(own))
        return ids

    async def stores(self):
        for enterprise in self.here.enterprises:
            case = self.kept[f"{enterprise}-case"]
            source = (enterprise, case, "text/plain")
            files = self.erasers.files
            if not await files.backend.list_keys(prefix=f"{enterprise}/"):
                await files.store_file(b"x", "a.log", *source)
            user = self.here.creators[enterprise]
            await self.erasers.sessions.set(f"s-{user}", {"user_id": user})
            item = self.kept[f"{enterprise}-item"]
            chunks = self.erasers.vectors.client.get_or_create_collection(KB_COLLECTION)
            chunks.upsert(
                ids=[f"{item}_chunk_0_a", f"{item}-unlisted_chunk_0_a"],
                embeddings=[[0.1] * 4] * 2,
                metadatas=[
                    {"enterprise_id": enterprise, "parent_document_id": parent}
                    for parent in (item, "of_no_row")
                ],
                documents=["c"] * 2,
            )

    async def left(self, enterprise):
        """Everything of a tenant, in every store."""
        counted = " UNION ALL ".join(
            f"SELECT '{name}', count(*) FROM {name} WHERE enterprise_id = :e"  # noqa: S608
            for name, table in _TABLES.items()
            if "enterprise_id" in table.columns
        )
        rows = await self.here.rows(counted, e=enterprise)
        found = sorted(name for name, count in rows for _ in range(count))
        found += await self.erasers.files.backend.list_keys(prefix=f"{enterprise}/")
        chunks = self.erasers.vectors.client.get_collection(KB_COLLECTION)
        found += chunks.get(where={"enterprise_id": enterprise})["ids"]
        user = self.here.creators[enterprise]
        if await self.erasers.sessions.get(f"s-{user}"):
            found.append("session")
        if enterprise == self.id:
            query = "SELECT invitation_id FROM team_invitations WHERE email = :m"
            found += [i for (i,) in await self.here.rows(query, m=self.email)]
            found += [*self.idp.present, *self.idp.users]
        return found + [f"traces-{n}" for n in range(self.traces.of.get(enterprise, 0))]

    async def ask(self, erase=True, **which):
        which = which or {"subject": self.subject}
        which = {"subject": None, "enterprise_id": None, **which}
        return await cli.erase_tenant(**which, erase=self.slug if erase else None)

    async def close(self, start=None):
        erasures = await self.records.list_erasures()
        revoke = self.revoker.revoke_user_tokens
        return erasures, await close_tenants(erasures, revoke, start)

    async def run(self):
        """What ``fm-finish-deletes`` does; how the tenant ended."""
        erasures, closed = await self.close()
        await finish_deletes(self.records, self.erasers.deletes)
        listed = await self.records.list_completed()
        await replay_deletes(listed, self.erasers.deletes)
        self.ends = await erase_tenants(erasures, closed, self.erasers)
        return self.ends[self.id]

    async def settle(self):
        """An hour passes for what is marked."""
        long_ago = datetime.now(timezone.utc) - timedelta(minutes=61)
        age = "UPDATE enterprises SET deleting_since = :t WHERE deleting_since > :t"
        await self.here.world.run(age, {"t": long_ago})

    async def erased(self):
        """Pass until the row is gone, and once more."""
        ends = [await self.run()]
        await self.settle()
        while ends[-1].text != "gone":
            assert len(ends) < 7, ends
            ends.append(await self.run())
        return ends

    async def unharmed(self):
        """The neighbour has all it had but its invitation to the person."""
        left = await self.left(self.neighbour)
        return sorted([*left, "team_invitations"]) == self.theirs


@pytest.fixture
async def world(here, composed, reset_container, monkeypatch):  # noqa: F811
    here.service, _ = await composed()
    here.knowledge = reset_container.get_knowledge_service()
    here.service.deletion_records = here.records
    here.knowledge._deletion_records = here.records
    world = _World(here, reset_container)
    await world.database()
    ids = await world.contents(world.neighbour)
    invitation = {"email": world.email, "status": "pending"}
    await world.add("team_invitations", dict(ids), **invitation)
    invitation = {"email": "other@example.com", "status": "revoked"}
    await world.add("team_invitations", ids, **invitation)
    await world.stores()
    world.traces.of = dict.fromkeys(here.enterprises, 3)
    world.idp.present, world.idp.users = {f"org-{world.id}"}, {world.subject}

    async def composed_command():
        return world.revoker, here.records

    monkeypatch.setattr(cli, "_composed", composed_command)
    world.theirs = sorted(await world.left(world.neighbour))
    world.bound = get_current_enterprise_id()
    yield world
    assert get_current_enterprise_id() == world.bound
    for enterprise in here.enterprises:
        for name in ("conversion_jobs", "cases"):
            query = f"DELETE FROM {name} WHERE enterprise_id = :e"  # noqa: S608
            await here.rows(query, e=enterprise)
    await here.rows("DELETE FROM enterprises WHERE slug = :s", s=world.slug)


@IN_OBJECTS
async def test_a_tenant_is_erased_and_its_neighbour_is_not(world):
    assert len(await world.left(world.id)) > 18
    assert await world.ask() == 0
    assert world.revoker.revoked == [world.account]
    # A case begun before the mark, and stored after it.
    first = await world.run()
    own = {"enterprise_id": world.id, "user_id": world.account}
    await world.add("cases", dict(own))
    assert first.text == "later: closed less than an hour ago"
    await world.settle()

    held = "later: its stores still held something"
    assert [(await world.run()).text for _ in range(3)] == [held, "erased", "gone"]

    assert await world.left(world.id) == []
    assert await world.unharmed()
    (erasure,) = await world.records.list_erasures()
    assert erasure.completed and erasure.ids["accounts"] == {world.account}
    assert (await world.run()).text == "gone"
    assert await world.unharmed()


#: Each place where a pass can stop: the owner's attribute, and the method.
STOPS = [
    ("revoker", "revoke_user_tokens"),
    ("case", "replay_delete"),
    ("document", "replay_delete"),
    ("traces", "erase_enterprise"),
    ("vectors", "delete_chunk_ids"),
    ("files", "erase_enterprise"),
    ("sessions", "erase_user"),
    ("provider", "retire_personal_organization"),
    ("provider", "delete_user"),
    ("records", "write"),
]


def _owner(world, name):
    if name == "revoker":
        return world.revoker
    deletes = world.erasers.deletes
    return deletes[name] if name in deletes else getattr(world.erasers, name)


@IN_OBJECTS
@pytest.mark.parametrize("before", [True, False], ids=["before", "after"])
@pytest.mark.parametrize("name, method", STOPS, ids=map("-".join, STOPS))
async def test_a_pass_that_stopped_anywhere_is_finished_by_the_next(
    world, monkeypatch, name, method, before
):
    """Before the call did its work, and after it, the first time it is made."""
    assert await world.ask() == 0
    await world.settle()
    owner, stopped = _owner(world, name), []
    real = getattr(owner, method)

    def stops(args):
        if stopped or (name == "records" and args[0].subject.kind != "enterprise"):
            return False
        stopped.append(args)
        return True

    def stop(*args, **kwargs):
        stopping = stops(args)
        done = None if stopping and before else real(*args, **kwargs)
        if stopping:
            raise ConnectionError("https://secret-host")
        return done

    async def stop_async(*args, **kwargs):
        stopping = stops(args)
        done = None if stopping and before else await real(*args, **kwargs)
        if stopping:
            raise ConnectionError("https://secret-host")
        return done

    monkeypatch.setattr(owner, method, stop if name == "provider" else stop_async)

    ends = await world.erased()

    assert stopped and [end.failed for end in ends].count(True) == 1
    assert "secret-host" not in str(ends)
    assert ends[-2].text == "erased" and await world.left(world.id) == []
    assert await world.unharmed()


@IN_OBJECTS
async def test_one_case_that_fails_does_not_stop_the_others(world, monkeypatch):
    own = {"enterprise_id": world.id, "user_id": world.account}
    broken = (await world.add("cases", dict(own), case_id="a_first"))["case_id"]
    await world.ask()
    await world.settle()
    service = world.erasers.deletes["case"]
    replay_delete = service.replay_delete

    async def failing(id, *rest):
        if id == broken:
            raise OSError("secret-host")
        return await replay_delete(id, *rest)

    monkeypatch.setattr(service, "replay_delete", failing)
    end = await world.run()
    assert end == ("failed: 1 of its cases and documents", True)
    left = await world.left(world.id)
    assert left.count("cases") == 1 and "knowledge_items" not in left


@IN_OBJECTS
async def test_a_case_added_during_a_pass_keeps_the_tenant(world, monkeypatch):
    """The row would take the case with it, and leave what is stored for it."""
    await world.ask()
    await world.settle()
    await world.run()

    async def adding(*args):
        own = {"enterprise_id": world.id, "user_id": world.account}
        await world.add("cases", own)
        return {}

    with monkeypatch.context() as patch:
        patch.setattr(module, "invitations_elsewhere", adding)
        end = await world.run()
    assert end.text == "later: something of it was added meanwhile"
    assert (await world.run()).text == "erased"


@IN_OBJECTS
@pytest.mark.parametrize(
    "restored", [("database",), ("stores",), ("database", "stores")], ids=str
)
@pytest.mark.parametrize("ended", [True, False], ids=["completed", "requested"])
async def test_what_a_restore_brought_back_goes_again(world, restored, ended):
    await world.ask()
    if ended:
        await world.erased()
    else:  # the marks are lost with the database
        await world.run()
    for each in restored:
        await getattr(world, each)()
    assert await world.left(world.id)

    _, closed = await world.close(BeforeStart())
    gone = ended and restored == ("stores",)
    assert closed[world.id] == ("gone" if gone else "closed", False)
    usable = "SELECT count(*) FROM enterprises WHERE deleted_at IS NULL AND slug = :s"
    assert (await world.here.rows(usable, s=world.slug))[0][0] == 0
    await world.erased()

    assert await world.left(world.id) == []
    # The restore also filled the neighbour's stores, with what it had.
    assert await world.unharmed()


@IN_OBJECTS
async def test_an_archive_that_lands_after_an_erasure_goes_with_the_next_pass(world):
    """Archiving that had lost the gate writes its objects late (#3576). No record of a
    delete names this case, whose replay would clear it before the erasure's does."""
    await world.ask()
    await world.erased()
    files, of_it = world.erasers.files, (world.id, "case_0a1b2c3d4e5f")
    key = files.archive_key(*of_it, str(uuid4()), "content.json")
    await files.store_archive_object(*of_it, key, b"x", "text/plain")
    assert await world.left(world.id) == [key]

    assert (await world.run()).text == "gone"

    assert await world.left(world.id) == []
    assert await world.unharmed()


@IN_OBJECTS
async def test_a_row_gone_with_its_erasure_not_ended_has_its_stores_cleared(world):
    """The database was restored to before the person signed up."""
    await world.ask()
    await world.no_row()

    unended = (
        "its row was gone before the erasure ended: the identity provider and the "
        "invitations elsewhere were not reached"
    )
    for _ in range(2):
        assert await world.run() == (unended, False)
    _, closed = await world.close(BeforeStart())
    assert closed[world.id] == (unended, False)

    left = await world.left(world.id)
    # The identity provider's are found through the row alone, as the invitation is.
    assert set(left[1:]) == {f"org-{world.id}", world.subject}
    assert sorted(await world.left(world.neighbour)) == world.theirs


@IN_OBJECTS
async def test_an_account_no_record_names_waits_for_the_command(world):
    """The record named no account: the backup of a later restore holds one."""
    await world.here.rows("DELETE FROM cases WHERE enterprise_id = :e", e=world.id)
    await world.here.rows("DELETE FROM users WHERE user_id = :u", u=world.account)
    assert await world.ask() == 0
    await world.person()
    await world.run()
    await world.settle()
    waits = "later: an account no record names: run fm-erase-tenant again"
    for _ in range(3):
        end = await world.run()
    assert end == (waits, False)
    left = await world.left(world.id)
    assert {"users", "session", world.subject, f"org-{world.id}"} <= set(left)
    assert not {"cases", "knowledge_items", "traces-0"} & set(left)
    assert world.account in world.revoker.revoked

    assert await world.ask(enterprise_id=world.id) == 0
    await world.erased()
    assert await world.left(world.id) == []


@IN_OBJECTS
async def test_a_failed_revocation_ends_the_pass_and_stops_a_start(world):
    await world.ask()
    await world.settle()
    world.revoker.error = ConnectionError("secret-host")
    before = await world.left(world.id)

    assert await world.run() == ("failed at close: ConnectionError", True)
    _, closed = await world.close(BeforeStart())
    assert closed[world.id].failed
    assert await world.left(world.id) == before
    world.revoker.error = None
    assert (await world.run()).text != "failed at close: ConnectionError"


@IN_OBJECTS
@pytest.mark.parametrize("missing", ["vectors", "files", "sessions", "provider"])
async def test_a_store_that_was_not_built_fails_the_pass(world, missing):
    """The traces are the one store that a deployment may not have."""
    await world.ask()
    await world.settle()
    built = getattr(world.erasers, missing)
    setattr(world.erasers, missing, None)
    world.erasers.traces = None

    assert await world.run() == (f"failed: not constructed: {missing}", True)
    setattr(world.erasers, missing, built)
    assert not (await world.run()).failed


@IN_OBJECTS
async def test_an_unreadable_record_closes_the_tenant_and_fails_the_pass(
    world, bucket
):  # noqa: F811
    await world.ask()
    (key,) = bucket.objects
    bucket.objects[key] = bucket.objects[key][:40]

    end = await world.run()

    assert end.failed and "a record of it could not be read" in end.text
    marked = "SELECT count(*) FROM enterprises WHERE deleting_since IS NOT NULL"
    marked += " AND deleted_at IS NOT NULL AND enterprise_id = :e"
    assert (await world.here.rows(marked, e=world.id))[0][0] == 1


@IN_OBJECTS
async def test_the_older_tenant_goes_first_with_the_case_that_names_the_account(
    world, capsys
):
    """As a retirement with ``fresh-tenant`` leaves it: the account moved on."""
    older = {"enterprise_id": f"ent_{uuid4().hex[:8]}"}
    when = datetime.now(timezone.utc) - timedelta(days=30)
    past = {"slug": world.slug, "created_at": when, "deleted_at": when}
    await world.add("enterprises", older, **past)
    await world.add("cases", {**older, "user_id": world.account})
    id = older["enterprise_id"]

    assert await world.ask() == 0

    out = capsys.readouterr().out
    assert out.index(f"{id}: recorded") < out.index(f"{world.id}: recorded")
    await world.run()
    # Only this one's hour has passed: it waits for the older one all the same.
    await world.settle()
    await world.here.world.run(
        "UPDATE enterprises SET deleting_since = :t WHERE enterprise_id = :e",
        {"t": datetime.now(timezone.utc), "e": id},
    )
    assert (await world.run()).text == "later: the person's older tenant goes first"
    await world.settle()
    for _ in range(4):
        await world.run()
    query = "SELECT count(*) FROM enterprises WHERE slug = :s"
    assert (await world.here.rows(query, s=world.slug))[0][0] == 0
    assert await world.left(world.id) == []


@IN_OBJECTS
async def test_the_person_signs_up_again_and_gets_an_empty_tenant(world):
    await world.ask()
    await world.erased()

    again = await SessionlessSSOPersonalEnterpriseRepository().provision(
        provider="workos",
        provider_user_id=world.subject,
        provider_org_id="org-new",
        name="Personal",
        slug=world.slug,
    )
    user = User(
        user_id=str(uuid4()),
        username=world.subject,
        email=world.email,
        display_name="Sam Stone",
        enterprise_id=again,
        sso_provider="workos",
        sso_provider_id=world.subject,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    await SessionlessUserRepository().save(user)
    world.here.creators[again] = user.user_id
    fresh = await world.left(again)
    rows = ["enterprises", "sso_org_mappings", "sso_personal_enterprises", "users"]
    assert again != world.id and sorted(fresh) == rows
    await world.stores()

    assert (await world.run()).text == "gone"
    assert await world.left(again) == fresh


@IN_OBJECTS
async def test_a_dry_run_writes_nothing_and_shows_what_would_go(world, capsys):
    before = await world.left(world.id)

    assert await world.ask(erase=False) == 0

    out = capsys.readouterr().out
    for line in ("Cases: 1", "Documents: 1", "Conversions: 1", "Files: 1"):
        assert re.search(line.replace(" ", " +"), out)
    assert "Marked:      no" in out and f"--erase {world.slug}" in out
    assert "Invitations in other enterprises: 1" in out and world.account in out
    assert world.email not in out
    assert await world.records.list_erasures() == [] == world.revoker.revoked
    assert await world.left(world.id) == before
    usable = "SELECT deleted_at FROM enterprises WHERE enterprise_id = :e"
    assert (await world.here.rows(usable, e=world.id))[0][0] is None
    # The positive control, and what the preview then shows.
    assert await world.ask() == 0 and len(await world.records.list_erasures()) == 1
    capsys.readouterr()
    assert await world.ask(erase=False) == 0
    assert "Marked:      no" not in capsys.readouterr().out


@IN_OBJECTS
@pytest.mark.parametrize("step", ["wait", "stores", "finish"])
async def test_a_row_that_goes_during_a_pass_is_left_to_the_next(
    world, monkeypatch, step
):
    """As another pass takes it: before the wait, amid the stores, before the end."""
    await world.ask()
    await world.settle()
    await world.run()
    erasures, closed = await world.close()

    async def goes(*args):
        await world.no_row()
        return 0 if step == "stores" else {}

    if step == "wait":
        await goes()
    elif step == "stores":
        monkeypatch.setattr(world.erasers.files, "erase_enterprise", goes)
    else:
        monkeypatch.setattr(module, "invitations_elsewhere", goes)
    ends = await erase_tenants(erasures, closed, world.erasers)

    assert closed[world.id].text == "closed"
    assert ends[world.id] == ("later: its row went during the pass", False)


@IN_OBJECTS
@pytest.mark.parametrize("replayed", [False, True], ids=["pass", "replay"])
async def test_an_account_that_moved_after_the_record_keeps_its_sessions(
    world, monkeypatch, replayed
):
    """The record landed, the mark did not, and the person joined a company."""
    monkeypatch.setattr(module, "mark_erasing", lambda tenant: 1 / 0)
    assert await world.ask() == 4
    monkeypatch.undo()
    # An account that the records name too, and that has no row.
    other = str(uuid4())
    await world.erasers.sessions.set("s-other", {"user_id": other})
    (erasure,) = await world.records.list_erasures()
    erasure.ids["accounts"].add(other)
    there = "UPDATE users SET enterprise_id = :n WHERE user_id = :u"
    await world.here.rows(there, n=world.neighbour, u=world.account)
    if replayed:
        await world.no_row()

    async def listed():
        return [erasure]

    monkeypatch.setattr(world.records, "list_erasures", listed)
    ends = [await world.run()]
    await world.settle()
    ends += [await world.run() for _ in range(2)]

    assert replayed or ends[-1].text == "erased"
    kept = await world.erasers.sessions.get(f"s-{world.account}")
    assert kept["user_id"] == world.account
    assert await world.erasers.sessions.get("s-other") is None


@IN_OBJECTS
async def test_an_invitation_goes_by_the_spelling_it_is_stored_in(world):
    """Case-folded, the two addresses are one."""
    name = uuid4().hex[:8]
    world.email = f"Ma\u00dfe-{name}@Example.com"
    there = "UPDATE users SET email = :m WHERE user_id = :u"
    await world.here.rows(there, m=world.email, u=world.account)
    ids = {"enterprise_id": world.neighbour}
    find = "SELECT team_id, invited_by FROM team_invitations WHERE enterprise_id = :e"
    team, by = (await world.here.rows(find, e=world.neighbour))[0]
    hers, other = f"ma\u00dfe-{name}@example.com", f"masse-{name}@example.com"
    for email in (hers, other):
        invitation = {"email": email, "status": "pending", "invited_by": by}
        await world.add("team_invitations", {**ids, "team_id": team}, **invitation)

    await world.ask()
    await world.erased()

    query = "SELECT email FROM team_invitations WHERE email IN (:a, :b)"
    assert await world.here.rows(query, a=hers, b=other) == [(other,)]


@IN_OBJECTS
async def test_an_error_after_one_tenant_was_recorded_is_not_a_refusal(
    world, monkeypatch, capsys
):
    older = {"enterprise_id": f"ent_{uuid4().hex[:8]}"}
    when = datetime.now(timezone.utc) - timedelta(days=30)
    past = {"slug": world.slug, "created_at": when, "deleted_at": when}
    await world.add("enterprises", older, **past)
    accounts, broken = cli._accounts, {world.id, older["enterprise_id"]}

    async def unread(session, tenants):
        if tenants[0] in broken and len(tenants) == 1:
            raise ConnectionError("secret-host")
        return await accounts(session, tenants)

    monkeypatch.setattr(cli, "_accounts", unread)
    # Nothing is recorded yet: the error is only an error.
    with pytest.raises(ConnectionError):
        await world.ask()
    assert await world.records.list_erasures() == []

    broken.remove(older["enterprise_id"])
    assert await world.ask() == 4

    err = capsys.readouterr().err
    assert "ConnectionError" in err and "secret-host" not in err
    assert "What is recorded goes ahead. Run it again." in err
    (erasure,) = await world.records.list_erasures()
    assert erasure.subject.id == older["enterprise_id"]


@IN_OBJECTS
@pytest.mark.parametrize("state", ["requested", "completed"])
async def test_a_record_of_no_personal_tenant_is_void(world, state):
    """For a company, by its id and in capitals, and for the default enterprise,
    beside a true one."""
    default, capitals = DEFAULT_TEST_ENTERPRISE_ID, world.neighbour.upper()
    world.here.creators[default] = str(uuid4())
    source = (default, "case_d", "text/plain")
    await world.erasers.files.store_file(b"x", "a.log", *source)
    others, named = (world.neighbour, default), (world.neighbour, default, capitals)
    for name in named:
        ids = {"accounts": [world.here.creators.get(name, str(uuid4()))]}
        false = _record(name, name, state=state, kind="enterprise", ids=ids)
        await world.records.write(false)
    before = [await world.left(other) for other in others]
    assert "session" in before[0] and all(before)
    void = "refused: not a personal tenant, so its record is void"

    # What a start gives is not failed, and still leads to no other step.
    erasures, closed = await world.close(BeforeStart())
    ends = await erase_tenants(erasures, closed, world.erasers)
    assert [ends[name] for name in named] == [(void, False)] * 3
    assert [await world.left(other) for other in others] == before

    assert await world.ask() == 0
    await world.erased()
    assert [world.ends[name] for name in named] == [(void, True)] * 3
    assert await world.left(world.id) == []
    assert await world.unharmed() and await world.left(default) == before[1]
    assert set(world.revoker.revoked) == {world.account}
    unmarked = "SELECT count(*) FROM enterprises WHERE enterprise_id IN (:a, :b)"
    unmarked += " AND deleting_since IS NULL AND deleted_at IS NULL"
    assert (await world.here.rows(unmarked, a=others[0], b=default))[0][0] == 2


@IN_OBJECTS
@ON_POSTGRESQL
async def test_a_void_record_waits_for_no_writer_of_the_enterprise(world):
    id = world.neighbour
    await world.records.write(_record(id, id, kind="enterprise"))
    lock = "SELECT 1 FROM enterprises WHERE enterprise_id = :e FOR UPDATE NOWAIT"
    user = world.here.world.row("users", {"enterprise_id": id})
    async with world.here.world.engine.connect() as writer:
        await writer.execute(insert(_TABLES["users"]).values(user))
        with pytest.raises(DBAPIError, match="could not obtain lock"):
            await world.here.rows(lock, e=id)
        # The limit is met only by a pass that waits for the writer.
        _, closed = await world.close(BeforeStart(store_seconds=5))
        await writer.rollback()
    assert closed[id].text.startswith("refused") and not closed[id].failed


@IN_OBJECTS
@pytest.mark.parametrize("name", ["session", "current_case_id"])
async def test_a_name_that_is_no_account_id_fails_the_pass(world, name):
    """Each is a part of the key of every session's open case."""
    key = f"session:session:s-{world.here.creators[world.neighbour]}:current_case_id"
    await world.redis.set(key, world.kept[f"{world.neighbour}-case"])
    await world.ask()
    await world.settle()
    ids = {"accounts": [name]}
    await world.records.write(_record(world.id, world.id, kind="enterprise", ids=ids))
    before = await world.left(world.id)

    _, closed = await world.close(BeforeStart())
    assert closed[world.id] == ("closed", False)
    for gone in (False, True):
        if gone:  # the replay, too
            await world.no_row()
            before = await world.left(world.id)
        for _ in range(2):
            end = await world.run()
            assert end == ("failed: a record names an account by no account id", True)
        assert await world.left(world.id) == before
        assert await world.redis.get(key)


REFUSED = {
    "slug": "and the slug is",
    "company": "is not a personal tenant",
    "gone": "has no row",
    "unknown": "exists",
    "two": "2 accounts",
    "service": "is a service account",
    "operator": "is an operator's",
    "elsewhere": "created 1 cases in",
}


@IN_OBJECTS
@pytest.mark.parametrize("why", REFUSED)
async def test_the_command_refuses(world, capsys, why):
    rows, own = world.here.rows, {"enterprise_id": world.id}
    which, erase = {"enterprise_id": world.id}, world.slug
    if why == "slug":
        erase = f"{world.slug}0"
    elif why == "company":
        which = {"enterprise_id": world.neighbour}
    elif why == "gone":
        which = {"enterprise_id": "ent_gone"}
    elif why == "unknown":
        which = {"subject": "user_unknown"}
    elif why == "two":
        await world.add("users", own)
    elif why in ("service", "operator"):
        changed = {
            "service": "account_kind = 'service'",
            "operator": 'dev_roles = \'["user", "platform_admin"]\'',
        }[why]
        await rows(f"UPDATE users SET {changed} WHERE user_id = :u", u=world.account)
    else:
        there = {"enterprise_id": world.neighbour, "user_id": world.account}
        await world.add("cases", there)
    which = {"subject": None, "enterprise_id": None, **which}

    assert await cli.erase_tenant(**which, erase=erase) == 1

    assert REFUSED[why] in capsys.readouterr().err
    assert await world.records.list_erasures() == [] == world.revoker.revoked


@IN_OBJECTS
async def test_no_account_here_means_the_person_lives_elsewhere(world, capsys):
    there = "UPDATE users SET enterprise_id = :n WHERE user_id = :u"
    await world.here.rows(there, n=world.neighbour, u=world.account)
    assert await world.ask() == 0
    assert "the person's lives elsewhere, and stays" in capsys.readouterr().out
    await world.erased()
    gone = set(await world.left(world.id))
    assert {"session", world.subject} < gone and "enterprises" not in gone
    query = "SELECT count(*) FROM users WHERE user_id = :u"
    assert (await world.here.rows(query, u=world.account))[0][0] == 1


@IN_OBJECTS
@pytest.mark.parametrize("fault", ["record", "commit", "revocation"])
async def test_what_was_not_confirmed_is_said_and_goes_ahead(
    world, monkeypatch, capsys, fault
):
    write, mark = world.records.write, module.mark_erasing
    if fault == "record":  # it landed, and the answer was lost

        async def lost(record, *, session=None):
            await write(record)
            raise ConnectionError("secret-host")

        monkeypatch.setattr(world.records, "write", lost)
    elif fault == "commit":

        def unanswered(tenant):
            raise ConnectionError("secret-host")

        monkeypatch.setattr(module, "mark_erasing", unanswered)
    else:
        world.revoker.error = ConnectionError("secret-host")

    assert await world.ask() == 4

    err = capsys.readouterr().err
    said = "still go ahead, and cannot be withdrawn"
    assert ("were not revoked" if fault == "revocation" else said) in err
    assert "secret-host" not in err
    monkeypatch.setattr(world.records, "write", write)
    monkeypatch.setattr(module, "mark_erasing", mark)
    world.revoker.error = None
    # The record is there, and the next pass closes a tenant with no mark.
    await world.erased()
    assert await world.left(world.id) == []


@IN_OBJECTS
@ON_POSTGRESQL
@pytest.mark.parametrize("kind", ["individual", "service"])
@pytest.mark.parametrize("first", ["account", "command"])
async def test_an_account_added_while_the_command_marks_is_seen_or_refused(
    world, monkeypatch, capsys, kind, first
):
    async def blocked(task):
        waiting = (
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock' AND cardinality(pg_blocking_pids(pid)) > 0 "
            "AND query ILIKE '%enterprises%'"
        )
        while not (await world.here.rows(waiting))[0][0]:
            assert not task.done(), "it did not wait for the other transaction's lock"

    now, name = datetime.now(timezone.utc), f"new_{uuid4().hex[:8]}"
    account = User(
        user_id=str(uuid4()),
        username=name,
        email=f"{name}@example.com",
        display_name="New",
        enterprise_id=world.id,
        account_kind=kind,
        created_at=now,
        updated_at=now,
    )
    tasks = []
    if first == "account":
        async with get_db_session() as session:
            commit = session.commit

            async def held():
                if not tasks:
                    tasks.append(asyncio.create_task(world.ask()))
                    await blocked(tasks[0])
                await commit()

            monkeypatch.setattr(session, "commit", held)
            await PostgreSQLUserRepository(session).save(account)
        assert await tasks[0] == 1
        err = capsys.readouterr().err
        assert "2 accounts" in err or "added" in err
        assert await world.records.list_erasures() == []
        return
    write = world.records.write

    async def adding(record, *, session=None):
        tasks.append(asyncio.create_task(SessionlessUserRepository().save(account)))
        await blocked(tasks[0])
        await write(record)

    monkeypatch.setattr(world.records, "write", adding)
    assert await world.ask() == 0
    with pytest.raises(ConflictError) as refused:
        await tasks[0]
    assert refused.value.conflict_reason == "enterprise_being_erased"


@IN_OBJECTS
async def test_the_status_counts_the_tenants_marked_for_over_a_day(world):
    before = await count_marked_enterprises(hours=24)
    await world.ask()
    assert await count_marked_enterprises(hours=24) == before
    age = "UPDATE enterprises SET deleting_since = :t WHERE enterprise_id = :e"
    long_ago = datetime.now(timezone.utc) - timedelta(hours=25)
    await world.here.world.run(age, {"t": long_ago, "e": world.id})
    assert await count_marked_enterprises(hours=24) == before + 1
