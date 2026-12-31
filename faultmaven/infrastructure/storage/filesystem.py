"""Filesystem storage backend implementation.

Provides local filesystem storage.

Usage:
    backend = FilesystemStorageBackend(storage_root="./data/evidence")
    await backend.store_file("org123/case456/file.log", data)
"""

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import aiofiles
import aiofiles.os

from faultmaven.infrastructure.storage.base import (
    IFileStorageBackend,
    StorageType,
    StoredFile,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_key
from faultmaven.utils.path_containment import PathEscape, resolve_within_root

logger = logging.getLogger(__name__)


class FilesystemStorageBackend(IFileStorageBackend):
    """Filesystem-based storage backend.

    Attributes:
        storage_root: Root directory for file storage
    """

    def __init__(self, storage_root: str = "./data/storage"):
        """Initialize filesystem storage backend.

        Args:
            storage_root: Root directory for file storage
        """
        self.storage_root = Path(storage_root)

        # No mkdir here. Construction happens lazily via get_storage_backend(),
        # which agent tools reach on a request path, and the storage root may
        # be a network mount where a synchronous mkdir blocks the event loop.
        # store_file creates directories asynchronously when it needs them;
        # a listing tolerates a root that does not exist yet, a lookup does not.
        logger.info(f"Filesystem storage initialized at {self.storage_root}")

    def _get_full_path(self, key: str) -> Path:
        """Resolve ``key`` to a path, refusing anything outside the root.

        Every filesystem operation in this backend goes through here first, so
        containment is checked once, before the first
        ``makedirs``/``open``/``remove``, and never after. What it hands back is
        the unresolved join — see below, that distinction is load-bearing.

        This used to be a denylist (``".." in key or key.startswith("/")``).
        Two properties the allowlist has that it did not (#1235):

        - A substring check does not resolve symlinks. Given a symlink
          ``linked`` inside the root pointing anywhere outside it, the key
          ``linked/evidence.log`` contains no ``..`` and does not start with
          ``/`` — the denylist admitted it and the write landed outside the
          root (measured; see the tests). ``resolve()`` + ``is_relative_to``
          refuses it, because containment is about where a path *lands*, not
          what it is named.
        - It couples "safe" to the positive property "the resolved path is
          inside the root" rather than to the absence of two textual markers,
          which is the invariant that can actually be asserted.

        The rule is ``utils.path_containment.resolve_within_root``, shared with
        the runbook tree (#1213/#1215/#1225) so the two subsystems cannot drift
        apart. No known key reaches here from user input — ``storage_key`` is
        minted by ``FileStorageService._generate_storage_key`` — so this is
        defense in depth and cross-subsystem consistency, not a live traversal.

        **What it returns is the UNRESOLVED join, deliberately.** Containment
        is decided on the resolved path; the filesystem operation is then
        performed on ``storage_root / key`` itself. For a read or a write the
        two are equivalent — ``open`` follows the link to the same in-root
        target — but for ``delete_file`` they are not: unlinking the RESOLVED
        path removes a symlink's target and leaves the key dangling, so the
        object disappears from ``list_keys`` (``is_file()`` is False on a broken
        link) and becomes unreachable by both the orphan sweep and
        ``fm-wipe-deployment``. In-root symlinks are legal here, so that is a
        silent data-loss shape, not a corner case. Unlinking the key's own path
        is also what this backend did before the guard existed.

        **The raised message is REDACTED, deliberately.** ``PathEscape``'s
        message carries resolved absolute paths and its docstring says that must
        never reach a client — and this backend's exceptions travel:
        ``FileStorageService.retrieve_file`` re-wraps them into a ``ServiceError``
        whose message carries theirs. So the detail is logged
        server-side and the exception names only the key, which the caller
        supplied and already has. The runbook tree keeps its detailed message
        because it translates at its service seams instead.

        Args:
            key: Storage key/path, relative to the storage root.

        Returns:
            ``storage_root / key`` — unresolved, and proven to resolve to a
            location strictly inside the storage root.

        Raises:
            PathEscape: the key resolves outside the storage root, resolves to
                the root itself, or cannot be resolved at all. Subclasses
                ``ValueError``, which is what this raised before. It is a plain
                ``PathEscape`` and never ``RunbookPathEscape`` — the knowledge
                scan catches that type in order to skip a file and continue, and
                must not do so for an unrelated subsystem's refusal.
        """
        candidate = self.storage_root / key
        try:
            resolve_within_root(
                candidate,
                root=self.storage_root,
                source=f"key={key!r}",
                subject="storage key",
                tree="storage",
            )
        except PathEscape as exc:
            logger.warning(
                "Refusing storage key %s: %s",
                loggable_key(key),
                exception_log_name(exc),
            )
            raise PathEscape(f"Invalid storage key: {key!r}") from exc
        return candidate

    async def store_file(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
    ) -> StoredFile:
        """Store a file to the filesystem.

        Args:
            key: Storage key/path for the file
            data: File content as bytes
            content_type: MIME type of the file
            metadata: Optional metadata (stored as sidecar JSON)

        Returns:
            StoredFile with file metadata
        """
        # Containment is checked HERE, before the makedirs below. A mkdir on an
        # escaped path materialises attacker-chosen directories outside the tree
        # whatever the write then does, and a containment check anchored on the
        # directory just created is circular (#1215's round-1 defect, #1235).
        full_path = self._get_full_path(key)

        # Create parent directories. Async, not Path.mkdir: the storage root
        # may be a network mount (an RWX volume shared between replicas), where
        # a synchronous mkdir is a blocking round-trip on the event loop.
        await aiofiles.os.makedirs(str(full_path.parent), exist_ok=True)

        # Write file
        async with aiofiles.open(full_path, "wb") as f:
            await f.write(data)

        # Store metadata as sidecar file if provided
        if metadata:
            import json

            metadata_path = full_path.with_suffix(full_path.suffix + ".meta")
            async with aiofiles.open(metadata_path, "w") as f:
                await f.write(
                    json.dumps(
                        {
                            "content_type": content_type,
                            "metadata": metadata,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                )

        logger.info(f"Stored file: {loggable_key(key)} ({len(data)} bytes)")

        return StoredFile(
            key=key,
            size_bytes=len(data),
            content_type=content_type,
            created_at=datetime.now(timezone.utc),
            metadata=metadata,
        )

    async def retrieve_file(self, key: str) -> Optional[bytes]:
        """Retrieve file content from filesystem.

        Args:
            key: Storage key/path for the file

        Returns:
            File content as bytes, or None if not found.

        Raises:
            OSError: any other error, the storage root not being there included.
        """
        full_path = self._get_full_path(key)

        try:
            async with aiofiles.open(full_path, "rb") as f:
                data = await f.read()
        except FileNotFoundError:
            return await self._not_found()

        logger.debug(f"Retrieved file: {loggable_key(key)} ({len(data)} bytes)")
        return data

    async def _not_found(self) -> None:
        """None, unless it is the storage root that is not there: that says
        nothing about the object, as a missing bucket does not."""
        if not await aiofiles.os.path.isdir(str(self.storage_root)):
            raise NotADirectoryError("The storage root is not a directory")

    async def delete_file(self, key: str) -> bool:
        """Delete a file from filesystem.

        Args:
            key: Storage key/path for the file

        Returns:
            True if file was deleted, False if not found
        """
        full_path = self._get_full_path(key)

        if not await aiofiles.os.path.exists(str(full_path)):
            return False

        await aiofiles.os.remove(str(full_path))

        # Also remove metadata sidecar if exists
        metadata_path = full_path.with_suffix(full_path.suffix + ".meta")
        if await aiofiles.os.path.exists(str(metadata_path)):
            await aiofiles.os.remove(str(metadata_path))

        logger.info(f"Deleted file: {loggable_key(key)}")
        return True

    async def get_file_info(self, key: str) -> Optional[StoredFile]:
        """Get file metadata without downloading content.

        Args:
            key: Storage key/path for the file

        Returns:
            StoredFile with metadata, or None if not found.

        Raises:
            OSError: as in :meth:`retrieve_file`.
        """
        full_path = self._get_full_path(key)

        try:
            stat = await aiofiles.os.stat(str(full_path))
        except FileNotFoundError:
            return await self._not_found()

        # Try to load metadata from sidecar file
        content_type = "application/octet-stream"
        metadata = None
        created_at = datetime.fromtimestamp(stat.st_ctime, tz=timezone.utc)

        metadata_path = full_path.with_suffix(full_path.suffix + ".meta")
        if await aiofiles.os.path.exists(str(metadata_path)):
            import json

            async with aiofiles.open(metadata_path, "r") as f:
                meta_data = json.loads(await f.read())
                content_type = meta_data.get("content_type", content_type)
                metadata = meta_data.get("metadata")
                if "created_at" in meta_data:
                    created_at = datetime.fromisoformat(meta_data["created_at"])

        return StoredFile(
            key=key,
            size_bytes=stat.st_size,
            content_type=content_type,
            created_at=created_at,
            metadata=metadata,
        )

    async def list_keys(self, prefix: str = "") -> List[str]:
        """List stored keys under a prefix.

        Walks only the directory the prefix names (everything up to its last
        ``/``; the storage root when it has none), so one case's listing does
        not walk every tenant's tree. A directory that cannot be read RAISES:
        ``rglob`` skipped one silently, which let the case delete report a
        case's uploads erased while the files sat in an unreadable directory
        (#1016). With no prefix (the orphan sweep, the deployment wipe) the walk
        covers the whole root, so one unreadable directory anywhere makes the
        listing raise: those callers fail loudly instead of acting on a partial
        listing. A base directory that does not exist yet lists nothing.

        Args:
            prefix: Only return keys starting with this string.

        Returns:
            Storage keys relative to the storage root, POSIX-separated so
            they round-trip through the same form ``store_file`` accepted.

        Raises:
            OSError: a directory under the base could not be read.
        """

        def _refuse(error: OSError) -> None:
            raise error

        def _walk() -> List[str]:
            # The existence check belongs in here too: on a network mount even
            # a stat is a blocking round-trip.
            head = prefix.rpartition("/")[0]
            base = self._get_full_path(head) if head else self.storage_root
            if not base.is_dir():
                return []

            keys = []
            for directory, _dirs, names in os.walk(base, onerror=_refuse):
                for name in names:
                    path = Path(directory) / name
                    # A broken link is not a stored object (as with rglob).
                    if not path.is_file():
                        continue
                    key = path.relative_to(self.storage_root).as_posix()
                    if key.startswith(prefix):
                        keys.append(key)
            return keys

        # A walk over a large evidence tree is blocking I/O — keep it off the
        # event loop like every other sweep in this codebase.
        return await asyncio.to_thread(_walk)

    def get_storage_type(self) -> StorageType:
        """Get the storage backend type.

        Returns:
            StorageType.FILESYSTEM
        """
        return StorageType.FILESYSTEM
