"""Deletion records as objects in an S3-compatible store outside the deployment.

The writing key needs only to create an object. Listing uses its own key pair,
which needs only to list: a key names the whole subject.
"""

import asyncio
import base64
import hashlib
import logging
import re
from functools import partial
from typing import Any, List

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from faultmaven.config.settings import DeletionRecordsSettings
from faultmaven.infrastructure.deletion_records import base

logger = logging.getLogger(__name__)

#: Seconds, per try, and two tries: a silent store fails a write in about 16.
TIMEOUTS = {"connect_timeout": 3, "read_timeout": 5}
RETRIES = {"mode": "standard", "total_max_attempts": 2}

PREFIX = "records/v1/"
#: The keys ``_write`` makes: kind, enterprise, subject, attempt and state.
_KEY = re.compile(
    rf"{PREFIX}(case|document)/({base.ID})/({base.ID})/{base.ID}"
    r"\.(requested|completed)\.json"
)
#: The form of an S3 ETag, which a web page's own ETag does not have.
_ETAG = re.compile(r'"?[0-9a-fA-F]{32}(-\d+)?"?')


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
        put = partial(
            self._writer.put_object,
            Bucket=self._bucket,
            Key=f"{PREFIX}{'/'.join(parts)}.{record.state}.json",
            Body=body,
            ContentType="application/json",
            ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(),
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
            # Any web server may answer 200. S3 answers with the object's ETag.
            if not _ETAG.fullmatch(answer.get("ETag", "")):
                raise base.DeletionRecordsError("The answer has no S3 ETag.")

    async def list_unfinished(self) -> List[base.Subject]:
        if self._reader is None:
            raise base.DeletionRecordsError(
                "Listing the deletion records needs DELETION_RECORDS_LIST_ACCESS_KEY_ID "
                "and DELETION_RECORDS_LIST_SECRET_ACCESS_KEY."
            )
        return await asyncio.to_thread(self._read_unfinished)

    def _read_unfinished(self) -> List[base.Subject]:
        subjects, passed_over = {"requested": set(), "completed": set()}, 0
        pages = self._reader.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=PREFIX
        )
        for page in pages:
            if "Name" not in page:  # every S3 listing has it, an empty one too
                raise base.DeletionRecordsError("The answer is not a bucket listing.")
            for entry in page.get("Contents", ()):
                if key := _KEY.fullmatch(entry["Key"]):
                    kind, enterprise, id, state = key.groups()
                    subject = base.Subject(kind=kind, id=id, enterprise_id=enterprise)
                    subjects[state].add(subject)
                else:
                    passed_over += 1
        if passed_over:
            logger.warning("%d keys listed are not deletion records", passed_over)
        return list(subjects["requested"] - subjects["completed"])
