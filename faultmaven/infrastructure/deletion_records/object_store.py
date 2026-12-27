"""Deletion records as objects in an S3-compatible store outside the deployment.

The writing key needs only to create an object. Listing uses its own key pair.
"""

import asyncio
import base64
import hashlib
from functools import partial
from typing import Any, List, get_args

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from faultmaven.config.settings import DeletionRecordsSettings
from faultmaven.infrastructure.deletion_records import base

#: Seconds, per try, and two tries: a silent store fails a write in about 16.
TIMEOUTS = {"connect_timeout": 3, "read_timeout": 5}
RETRIES = {"mode": "standard", "total_max_attempts": 2}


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
        name = f"{record.attempt_id}.{record.state}.json"
        put = partial(
            self._writer.put_object,
            Bucket=self._bucket,
            Key=f"records/v1/{subject.kind}/{subject.id}/{name}",
            Body=body,
            ContentType="application/json",
            ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(),
            IfNoneMatch="*",
        )
        try:
            await asyncio.to_thread(put)
        except ClientError as e:
            # 412: the object is there, so this record was written before.
            if e.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise

    async def list_unfinished(self) -> List[base.Subject]:
        if self._reader is None:
            raise base.DeletionRecordsError(
                "Listing the deletion records needs DELETION_RECORDS_LIST_ACCESS_KEY_ID "
                "and DELETION_RECORDS_LIST_SECRET_ACCESS_KEY."
            )
        return await asyncio.to_thread(self._read_unfinished)

    def _read_unfinished(self) -> List[base.Subject]:
        records = {"requested": {}, "completed": {}}  # one key per subject
        for kind in get_args(base.Subject.model_fields["kind"].annotation):
            pages = self._reader.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=f"records/v1/{kind}/"
            )
            for key in (o["Key"] for page in pages for o in page.get("Contents", ())):
                subject, _, name = key.rpartition("/")
                records[name.split(".")[-2]][subject] = key
        unfinished = []
        # A key does not name the enterprise; the record does.
        for subject in records["requested"].keys() - records["completed"].keys():
            key = records["requested"][subject]
            body = self._reader.get_object(Bucket=self._bucket, Key=key)["Body"].read()
            unfinished.append(base.DeletionRecord.model_validate_json(body).subject)
        return unfinished
