"""Bounded, deterministic report publication; platform credentials stay on worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

from dxscale.contracts.execution import ExecutionResult, RunReference


class S3ReportStore:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls):
        import boto3
        from botocore.config import Config

        from dxscale.settings import get_settings

        settings = get_settings()
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 3}),
        )
        return cls(client, settings.s3_bucket)

    async def publish(self, reference: RunReference, result: ExecutionResult) -> dict:
        if any(
            not re.fullmatch(r"[A-Za-z0-9_-]+", value)
            for value in (reference.tenant_id, reference.run_id)
        ):
            raise ValueError("invalid_artifact_scope")
        data = json.dumps(
            {"schema_version": 1, "result": result.result},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(data) > 131072:
            raise ValueError("report_too_large")
        # Retry identical reports under one identity without allowing different
        # bytes to replace an already published report. Existing stored keys remain
        # readable through the unchanged artifact metadata/download contract.
        digest = hashlib.sha256(data).hexdigest()
        key = f"{reference.tenant_id}/{reference.run_id}/reports/{digest}.json"
        await asyncio.to_thread(
            self.client.put_object,
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType="application/json",
        )
        return {
            "object_key": key,
            "filename": "report.json",
            "media_type": "application/json",
            "size_bytes": len(data),
        }
