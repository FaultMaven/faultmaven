"""
Redis implementation of ISessionStore interface.

This module provides a Redis-based session store that implements
the ISessionStore interface. Works with both real Redis (cloud)
and FakeRedis (local deployment) — the client is injected via DI.

Each user's sessions are indexed in a set, ``sessions:user:<user_id>``, so a
user's sessions are a set read rather than a keyspace scan (#2297). The store
lists one user's sessions and never every user's: nothing in production reads
such a listing, and enumerating sessions across users is what #1447 closed.

The store owns a session's lifetime (#2301). It is built with one TTL,
``SESSION_TIMEOUT_MINUTES`` (``create_session_store``), and every session write
sets it and stamps the record's ``expires_at`` with the instant it lapses. A
session therefore lives that long past its last write, and its ``expires_at``
is the moment Redis drops it.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Union

from redis.exceptions import BusyLoadingError, OutOfMemoryError, ReadOnlyError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from faultmaven.exceptions import SessionStoreException, SessionWriteConflict
from faultmaven.models.common import SessionContext
from faultmaven.models.interfaces import ISessionStore
from faultmaven.utils.datetime import parse_utc_timestamp
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id
from faultmaven.utils.serialization import to_json_compatible

logger = logging.getLogger(__name__)

#: Redis prefixes: sessions, per-client index, per-user index (#2958).
SESSION_PREFIX = "session:"
CLIENT_INDEX_PREFIX = "client_index:"
USER_INDEX_PREFIX = "sessions:user:"

#: Compare-and-delete: delete the key only while it still holds the value.
_DELETE_IF_HOLDS = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

#: Write a session and index it under its user, in one step. The index's TTL is
#: raised to the session's and never lowered, so the index lapses with its
#: longest-lived member: Redis tells nobody when a key's TTL lapses, and an index
#: without a TTL would outlive every session it names. Given ARGV[4], it writes
#: only while the key holds exactly those bytes (#1854).
_SAVE_AND_INDEX = """
if ARGV[4] and redis.call('GET', KEYS[1]) ~= ARGV[4] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('SADD', KEYS[2], ARGV[3])
if redis.call('TTL', KEYS[2]) < tonumber(ARGV[2]) then
    redis.call('EXPIRE', KEYS[2], ARGV[2])
end
return 1
"""

#: Read the members' sessions, and drop from the index each member whose session
#: key is gone, in one step: a session re-written between a separate read and
#: SREM would lose its index entry. KEYS[1] is the index, KEYS[2..n] the members'
#: session keys, and ARGV the members in the same order.
_READ_AND_PRUNE = """
local live = {}
for i, member in ipairs(ARGV) do
    local value = redis.call('GET', KEYS[i + 1])
    if value then
        live[#live + 1] = value
    else
        redis.call('SREM', KEYS[1], member)
    end
end
return live
"""

#: What the client raises when Redis cannot answer now: unreachable, timed out,
#: loading, a read-only replica, out of memory, or the socket (``OSError`` holds
#: the builtin ``ConnectionError`` and ``TimeoutError``). The store reports
#: these as ``SessionStoreException``, its contract's failure (#2985). Anything
#: else, a ``ResponseError`` such as WRONGTYPE or a ``DataError`` included, is a
#: bug and propagates as itself.
_DRIVER_FAILURES: tuple[type[BaseException], ...] = (
    RedisConnectionError,
    RedisTimeoutError,
    BusyLoadingError,
    ReadOnlyError,
    OutOfMemoryError,
    OSError,
)

#: How many read-and-write attempts ``mutate_session`` makes in all.
_MUTATE_ATTEMPTS = 5

#: Keys per command in ``erase_user``.
_ERASE_BATCH = 500


class RedisSessionStore(ISessionStore):
    """Redis implementation of the ISessionStore interface.

    Works identically with real Redis and FakeRedis.
    """

    def __init__(self, redis_client, *, session_ttl_seconds: int):
        """Initialize Redis session store.

        Args:
            redis_client: Async Redis-compatible client (real or FakeRedis).
            session_ttl_seconds: The TTL every session write sets, and the
                default of ``set`` and ``extend_ttl``. Required: the store has
                no lifetime of its own, and composition passes
                ``SESSION_TIMEOUT_MINUTES`` (#2301).
        """
        if session_ttl_seconds < 1:
            raise ValueError(
                f"session_ttl_seconds must be at least 1 (got {session_ttl_seconds})"
            )
        self.redis_client = redis_client
        self.session_ttl_seconds = session_ttl_seconds
        self.prefix = SESSION_PREFIX
        #: Outside ``prefix``: ``get``/``set`` take caller-supplied session ids
        #: under it, and ``delete_keys_holding`` scans it.
        self.user_index_prefix = USER_INDEX_PREFIX

    def _user_index_key(self, user_id: str) -> str:
        """The set holding the ids of ``user_id``'s sessions."""
        return f"{self.user_index_prefix}{user_id}"

    @staticmethod
    def _serialize(value: Union[Dict, Any]) -> str:
        """``value`` as ``set`` stores it; a dict gains ``last_activity`` if absent."""
        if isinstance(value, dict):
            if "last_activity" not in value:
                value["last_activity"] = to_json_compatible(datetime.now(timezone.utc))
            value = to_json_compatible(value)
        return json.dumps(value)

    async def get(self, key: str) -> Optional[Dict]:
        """Get session data by key."""
        try:
            full_key = f"{self.prefix}{key}"
            data = await self.redis_client.get(full_key)

            if data:
                try:
                    return json.loads(data)
                except json.JSONDecodeError:
                    return None
            return None
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis get operation failed for key {loggable_id(key)}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def set(
        self, key: str, value: Union[Dict, Any], ttl: Optional[int] = None
    ) -> None:
        """Set session data with optional TTL."""
        try:
            full_key = f"{self.prefix}{key}"
            serialized = self._serialize(value)
            ttl = ttl if ttl is not None else self.session_ttl_seconds

            await self.redis_client.set(full_key, serialized, ex=ttl)
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis set operation failed for key {key}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def delete(self, key: str) -> bool:
        """Delete session by key."""
        try:
            result = await self.redis_client.delete(f"{self.prefix}{key}")
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis delete operation failed for key {key}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return result > 0

    async def exists(self, key: str) -> bool:
        """Check if session exists."""
        try:
            found = await self.redis_client.exists(f"{self.prefix}{key}")
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis exists operation failed for key {key}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return found > 0

    async def extend_ttl(self, key: str, ttl: Optional[int] = None) -> bool:
        """Extend session TTL."""
        ttl = ttl if ttl is not None else self.session_ttl_seconds
        try:
            return await self.redis_client.expire(f"{self.prefix}{key}", ttl)
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis expire operation failed for key {key}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def find_by_user_and_client(
        self, user_id: str, client_id: str
    ) -> Optional[str]:
        """Find session ID by user_id and client_id combination."""
        try:
            client_index_key = f"{CLIENT_INDEX_PREFIX}{user_id}:{client_id}"
            session_id = await self.redis_client.get(client_index_key)

            if session_id:
                if isinstance(session_id, bytes):
                    session_id = session_id.decode("utf-8")
                return session_id
            return None
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis find_by_user_and_client failed for user {user_id}, "
                f"client {loggable_id(client_id)}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def index_session_by_client(
        self, user_id: str, client_id: str, session_id: str, ttl: int
    ) -> None:
        """Create or update client index entry."""
        try:
            client_index_key = f"{CLIENT_INDEX_PREFIX}{user_id}:{client_id}"
            pipe = self.redis_client.pipeline()
            pipe.set(client_index_key, session_id, ex=ttl)
            await pipe.execute()
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis index_session_by_client failed for user {user_id}, "
                f"client {loggable_id(client_id)}, session {session_id}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def remove_client_index(self, user_id: str, client_id: str) -> None:
        """Remove client index entry."""
        try:
            client_index_key = f"{CLIENT_INDEX_PREFIX}{user_id}:{client_id}"
            await self.redis_client.delete(client_index_key)
        except Exception as e:
            logger.warning(
                f"Redis remove_client_index failed for user {user_id}, "
                f"client {loggable_id(client_id)}: {exception_log_name(e)}"
            )

    async def increment_counter(self, key: str, ttl: Optional[int] = None) -> int:
        """Increment an atomic counter."""
        try:
            full_key = f"{self.prefix}{key}"
            value = await self.redis_client.incr(full_key)

            if ttl and value == 1:
                await self.redis_client.expire(full_key, ttl)

            return value
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis increment operation failed for key {key}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

    async def delete_keys_holding(self, match: str, value: Any) -> int:
        """SCAN the prefixed ``match`` and compare-and-delete each key against
        ``value`` serialised as ``set`` stores it (``json.dumps``)."""
        stored = json.dumps(value)
        deleted = 0
        try:
            async for key in self.redis_client.scan_iter(
                match=f"{self.prefix}{match}", count=1000
            ):
                deleted += int(
                    await self.redis_client.eval(_DELETE_IF_HOLDS, 1, key, stored)
                )
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis delete_keys_holding failed for {match}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return deleted

    # High-level session management methods. Every session write goes through
    # ``_write_session`` and every session delete through ``delete_session`` or
    # ``mutate_session``'s eviction, so the user index and the record's
    # ``expires_at`` follow them. ``set``, ``extend_ttl`` and ``delete`` above
    # are plain key operations and touch neither.

    async def _write_session(
        self,
        session_id: str,
        session_data: Dict[str, Any],
        expected: Optional[str] = None,
    ) -> Optional[datetime]:
        """Store a session for ``session_ttl_seconds``, indexed under its user
        (one with no user is refused), and return the instant it lapses.

        The record's ``expires_at`` is set to that instant, so it never claims
        a lifetime the key does not have. Given ``expected``: None if the key
        no longer holds it, and nothing written.
        """
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=self.session_ttl_seconds
        )
        session_data["expires_at"] = to_json_compatible(expires_at)
        user_id = session_data.get("user_id")
        if not user_id:
            raise ValueError(f"Session {session_id} names no user; not written")

        try:
            written = await self.redis_client.eval(
                _SAVE_AND_INDEX,
                2,
                f"{self.prefix}{session_id}",
                self._user_index_key(user_id),
                self._serialize(session_data),
                self.session_ttl_seconds,
                session_id,
                *(() if expected is None else (expected,)),
            )
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis session write failed for session {session_id}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return expires_at if int(written) else None

    @staticmethod
    def _to_session_context(session_data: Dict[str, Any]) -> SessionContext:
        """A stored session record as a ``SessionContext``."""
        created_at = parse_utc_timestamp(session_data["created_at"])
        last_activity = parse_utc_timestamp(session_data["last_activity"])
        updated_at = parse_utc_timestamp(
            session_data.get("updated_at", session_data["last_activity"])
        )
        expires_at = (
            parse_utc_timestamp(session_data["expires_at"])
            if session_data.get("expires_at")
            else None
        )

        return SessionContext(
            session_id=session_data["session_id"],
            user_id=session_data.get("user_id"),
            client_id=session_data.get("client_id"),
            session_resumed=session_data.get("session_resumed", False),
            provider_session_id=session_data.get("provider_session_id"),
            created_at=created_at,
            last_activity=last_activity,
            updated_at=updated_at,
            expires_at=expires_at,
            metadata=session_data.get("metadata", {}),
            status=session_data.get("status", "active"),
            session_type=session_data.get("session_type", "troubleshooting"),
        )

    async def get_session(
        self, session_id: str, validate: bool = True
    ) -> Optional[SessionContext]:
        """Get session by ID."""
        session_data = await self.get(session_id)
        if not session_data:
            return None
        return self._to_session_context(session_data)

    async def save(self, session: SessionContext) -> None:
        """Save session context to Redis for ``session_ttl_seconds``.

        Sets ``session.expires_at`` to the instant the write lapses, so the
        caller holds the expiry it just bought, as the stored record does.
        """
        session.expires_at = await self._write_session(
            session.session_id, self._record(session)
        )

    async def mutate_session(
        self,
        session_id: str,
        mutate: Callable[[SessionContext], Optional[SessionContext]],
    ) -> Optional[SessionContext]:
        """``ISessionStore.mutate_session``: retried from the read while a
        concurrent write lands first, ``_MUTATE_ATTEMPTS`` attempts in all. An
        expired record is deleted by compare-and-delete, never written."""
        key = f"{self.prefix}{session_id}"
        for _ in range(_MUTATE_ATTEMPTS):
            try:
                raw = await self.redis_client.get(key)
            except _DRIVER_FAILURES as e:
                logger.error(
                    f"Redis get operation failed for key {loggable_id(session_id)}: {exception_log_name(e)}"
                )
                raise SessionStoreException("Redis operation failed") from e
            if raw is None:
                return None
            try:
                stored = json.loads(raw)
            except json.JSONDecodeError:
                return None
            session = self._to_session_context(stored)
            if session.expires_at and datetime.now(timezone.utc) > session.expires_at:
                try:
                    if not await self.redis_client.eval(_DELETE_IF_HOLDS, 1, key, raw):
                        continue  # rewritten since the read: apply to that
                    await self.redis_client.srem(
                        self._user_index_key(session.user_id), session_id
                    )
                except _DRIVER_FAILURES as e:
                    logger.error(
                        f"Redis expired-session delete failed for {session_id}: {exception_log_name(e)}"
                    )
                    raise SessionStoreException("Redis operation failed") from e
                return None
            session = mutate(session)
            if session is None:
                return None
            expires_at = await self._write_session(
                session_id, self._record(session), expected=raw
            )
            if expires_at is not None:
                session.expires_at = expires_at
                return session
        raise SessionWriteConflict(f"Session {session_id} kept changing; not written")

    @staticmethod
    def _record(session: SessionContext) -> Dict[str, Any]:
        """``session`` as the store writes it, before its ``expires_at``."""
        return {
            "session_id": session.session_id,
            "user_id": session.user_id,
            "client_id": session.client_id,
            "created_at": to_json_compatible(session.created_at),
            "last_activity": to_json_compatible(session.last_activity),
            "updated_at": to_json_compatible(session.updated_at),
            "metadata": session.metadata or {},
            "session_resumed": session.session_resumed,
            "provider_session_id": session.provider_session_id,
            "status": session.status,
            "session_type": session.session_type,
        }

    async def delete_session(self, session_id: str) -> bool:
        """Delete a session and its entry in its user's index."""
        session_data = await self.get(session_id)
        user_id = (
            session_data.get("user_id") if isinstance(session_data, dict) else None
        )
        if not user_id:
            return await self.delete(session_id)

        pipe = self.redis_client.pipeline(transaction=True)
        pipe.delete(f"{self.prefix}{session_id}")
        pipe.srem(self._user_index_key(user_id), session_id)
        try:
            deleted, _ = await pipe.execute()
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis session delete failed for session {session_id}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return deleted > 0

    async def erase_user(self, user_id: str) -> int:
        """Delete every key that belongs to ``user_id`` and return how many
        (#3569): its sessions, its client indexes, its index, and whatever else
        is kept under the session prefix by its id or by a session's id.

        The records are scanned, not only the index read: a session written
        before the index existed is in no index, and :meth:`list_sessions` skips
        an unreadable one. An unreadable record names nobody, so the index
        decides for it; a readable one that names another user is kept.

        Raises:
            ValueError: ``user_id`` is empty.
            SessionStoreException: Redis could not answer. Run it again.
        """
        if not user_id:
            raise ValueError("No user id: nothing erased")

        def text(raw: Union[bytes, str]) -> str:
            return raw.decode("utf-8") if isinstance(raw, bytes) else raw

        redis, index_key = self.redis_client, self._user_index_key(user_id)
        try:
            indexed = {text(m) for m in await redis.smembers(index_key)}
            names = [
                text(k)
                async for k in redis.scan_iter(match=f"{self.prefix}*", count=1000)
            ]
            named = {user_id} | indexed
            for start in range(0, len(names), _ERASE_BATCH):
                batch = names[start : start + _ERASE_BATCH]
                for name, value in zip(batch, await redis.mget(batch)):
                    owner = self._record_owner(value)
                    if owner == user_id:
                        named.add(name[len(self.prefix) :])
                    elif owner:
                        named.discard(name[len(self.prefix) :])
            doomed = [n for n in names if not named.isdisjoint(n.split(":")[1:])]
            # Compared, not matched: an id is not a glob.
            clients = f"{CLIENT_INDEX_PREFIX}{user_id}:"
            async for key in redis.scan_iter(match=f"{CLIENT_INDEX_PREFIX}*"):
                if text(key).startswith(clients):
                    doomed.append(text(key))
            doomed.append(index_key)
            deleted = 0
            for start in range(0, len(doomed), _ERASE_BATCH):
                deleted += await redis.delete(*doomed[start : start + _ERASE_BATCH])
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis erase_user failed for user {user_id}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e
        return deleted

    @staticmethod
    def _record_owner(value: Optional[Union[bytes, str]]) -> Optional[str]:
        """The user a stored value names, or None: it is gone, unreadable, or no
        session record."""
        try:
            record = json.loads(value) if value else None
        except ValueError:
            return None
        return record.get("user_id") if isinstance(record, dict) else None

    async def list_sessions(self, user_id: str) -> List[SessionContext]:
        """``user_id``'s live sessions, oldest first.

        Reads the user's index and prunes from it every session whose key has
        expired or been deleted. A session written before the index existed is
        not listed until it is written again.
        """
        index_key = self._user_index_key(user_id)
        try:
            members = sorted(
                m.decode("utf-8") if isinstance(m, bytes) else m
                for m in await self.redis_client.smembers(index_key)
            )
            if not members:
                return []
            values = await self.redis_client.eval(
                _READ_AND_PRUNE,
                1 + len(members),
                index_key,
                *(f"{self.prefix}{member}" for member in members),
                *members,
            )
        except _DRIVER_FAILURES as e:
            logger.error(
                f"Redis list_sessions failed for user {user_id}: {exception_log_name(e)}"
            )
            raise SessionStoreException("Redis operation failed") from e

        sessions = []
        for value in values:
            # Any exception: the parse is pure, so whatever it raises means the
            # record is corrupt (a ``created_at`` of null raises AttributeError,
            # not ValueError). One bad record must not fail the listing, and with
            # it the limit check on every create, until its TTL lapses.
            try:
                session = self._to_session_context(json.loads(value))
            except Exception as e:
                logger.warning(
                    f"Skipping unreadable session of user {user_id}: "
                    f"{exception_log_name(e)}"
                )
                continue
            # The index names this user's sessions; the record is the authority.
            if session.user_id == user_id:
                sessions.append(session)

        sessions.sort(key=lambda s: s.created_at)
        return sessions
