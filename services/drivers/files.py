import asyncio
import mimetypes
import os
from datetime import timedelta
from functools import cache
from pathlib import Path
from uuid import uuid4

from core.auth import create_token, read_token, unauthorized

BUCKET = os.getenv("DOCUMENTS_BUCKET")
FOLDER = Path(os.getenv("DOCUMENTS_DIR", "/tmp/documents"))
LINK_SECONDS = 300
SIGNATURES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png", b"%PDF-": ".pdf"}


def suffix(data: bytes) -> str | None:
    return next((end for start, end in SIGNATURES.items() if data.startswith(start)), None)


@cache
def _s3():
    import boto3
    from botocore.config import Config
    return boto3.client("s3", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))


async def save(driver_id: str, data: bytes) -> str:
    ref = f"drivers/{driver_id}/{uuid4().hex}{suffix(data)}"

    def write():
        if BUCKET:
            _s3().put_object(Bucket=BUCKET, Key=ref, Body=data, ContentType=mimetypes.guess_type(ref)[0])
        else:
            path = FOLDER / ref
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    await asyncio.to_thread(write)
    return ref


async def link(ref: str) -> str:
    if BUCKET:
        return await asyncio.to_thread(lambda: _s3().generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": ref}, ExpiresIn=LINK_SECONDS))
    return f"/api/v1/local-files/{create_token('file', ref, '', timedelta(seconds=LINK_SECONDS))[0]}"


def read_local(token: str) -> Path:
    if BUCKET:
        raise unauthorized()
    return FOLDER / read_token("file", token)["sub"]
