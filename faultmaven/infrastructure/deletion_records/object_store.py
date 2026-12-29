"""Deletion records as objects in an S3-compatible store outside the deployment.

The writing key needs only to create an object. Listing uses its own key pair,
which needs to list, and to read an object: a key names the whole subject, and the
record of a document's delete names what else went with it.
"""

import asyncio
import base64
import hashlib
import logging
import re
from functools import partial
from typing import Any, Dict, Iterator, List, Optional, Tuple, get_args

import boto3
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    FlexibleChecksumError,
    ResponseStreamingError,
)

from faultmaven.config.settings import DeletionRecordsSettings
from faultmaven.infrastructure.deletion_records import base

logger = logging.getLogger(__name__)

#: Seconds, per try, and two tries: a silent store fails a write in about 16.
TIMEOUTS = {"connect_timeout": 3, "read_timeout": 5}
RETRIES = {"mode": "standard", "total_max_attempts": 2}

PREFIX = "records/v1/"
_KIND = "|".join(get_args(base.Subject.model_fields["kind"].annotation))
_STATE = "|".join(get_args(base.DeletionRecord.model_fields["state"].annotation))
#: The keys ``_write`` makes: kind, enterprise, subject, attempt and state.
_KEY = re.compile(
    rf"{PREFIX}({_KIND})/({base.ID})/({base.ID})/{base.ID}\.({_STATE})\.json"
)


class ObjectStoreDeletionRecords(base.IDeletionRecords):
    adapter = "object_store"

    def __init__(self, settings: DeletionRecordsSettings) -> None:
        def client(key_id: Any, secret: Any) -> Any:
            style = {"addressing_style": "path"}
            return boto3.client(
                "s3",
                endpoint_url=settings.endpoint,
                region_name=settings.region,
                aws_access_key_id=key_id,
                aws_secret_access_key=secret.get_secret_value(),
                config=Config(s3=style, retries=RETRIES, **TIMEOUTS),
            )

        self._bucket = settings.bucket
        self._writer = client(settings.access_key_id, settings.secret_access_key)
        listing = (settings.list_access_key_id, settings.list_secret_access_key)
        self._reader = client(*listing) if all(listing) else None

    async def _write(self, record: base.DeletionRecord) -> None:
        subject, body = record.subject, record.model_dump_json().encode()
        parts = (subject.kind, subject.enterprise_id, subject.id, record.attempt_id)
        checksum = base64.b64encode(hashlib.sha256(body).digest()).decode()
        put = partial(
            self._writer.put_object,
            Bucket=self._bucket,
            Key=f"{PREFIX}{'/'.join(parts)}.{record.state}.json",
            Body=body,
            ContentType="application/json",
            ChecksumSHA256=checksum,
            IfNoneMatch="*",
        )
        try:
            answer = await asyncio.to_thread(put)
        except ClientError as e:
            # The key exists, so this record was written before. Another web
            # server's 412 does not have this code.
            if e.response["Error"]["Code"] != "PreconditionFailed":
                raise
        else:
            # Any web server may answer 200. The store returns the checksum.
            if answer.get("ChecksumSHA256") != checksum:
                raise base.DeletionRecordsError("The store returned no such checksum.")

    async def list_requested(self) -> List[base.Subject]:
        return await asyncio.to_thread(self._read_requested)

    async def list_completed(self) -> List[base.Completed]:
        return await asyncio.to_thread(self._read_completed)

    async def list_erasures(self) -> List[base.Erasure]:
        return await asyncio.to_thread(self._read_erasures)

    def _read_requested(self) -> List[base.Subject]:
        return list({s for _, s, state in self._listed() if state == "requested"})

    def _read_completed(self) -> List[base.Completed]:
        found: Dict[base.Subject, base.Completed] = {}
        for key, subject, state in self._listed():
            if state == "completed":
                completed = found.setdefault(subject, base.Completed(subject))
                if subject.kind == "document":
                    completed.add(self._body(key))
        return list(found.values())

    def _read_erasures(self) -> List[base.Erasure]:
        return base.erasures(
            (subject.id, state, self._body(key))
            for key, subject, state in self._listed("enterprise/")
        )

    def _body(self, key: str) -> Optional[bytes]:
        """One record, or ``None`` when the store says that it has no such object, or
        sends it damaged. Any other failure is the store's, and is raised. A body
        that is damaged or breaks off is read once more, and that read decides."""
        for last in (False, True):
            try:
                answer = self._reader.get_object(Bucket=self._bucket, Key=key)
            except self._reader.exceptions.NoSuchKey:
                return None
            try:
                return answer["Body"].read()
            except FlexibleChecksumError:
                continue
            except ResponseStreamingError:
                if last:
                    raise
        return None

    def _listed(self, kind: str = "") -> Iterator[Tuple[str, base.Subject, str]]:
        """Each record's key, with the subject and the state it names. ``kind``: the
        part of the key that names one, to list only its records."""
        if self._reader is None:
            raise base.DeletionRecordsError(
                "Listing the deletion records needs DELETION_RECORDS_LIST_ACCESS_KEY_ID "
                "and DELETION_RECORDS_LIST_SECRET_ACCESS_KEY."
            )
        passed_over = 0
        pages = self._reader.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=PREFIX + kind
        )
        for page in pages:
            if page.get("Name") != self._bucket:  # an empty page has it too
                raise base.DeletionRecordsError("The answer does not list the bucket.")
            if page.get("IsTruncated") and not page.get("NextContinuationToken"):
                raise base.DeletionRecordsError("The listing was cut short.")
            for entry in page.get("Contents", ()):
                if key := _KEY.fullmatch(entry["Key"]):
                    kind, enterprise, id, state = key.groups()
                    subject = base.Subject(kind=kind, id=id, enterprise_id=enterprise)
                    yield entry["Key"], subject, state
                else:
                    passed_over += 1
        if passed_over:
            logger.warning("%d keys listed are not deletion records", passed_over)
