"""Object storage (Alarik / S3) + shared database persistence.

Both the Next.js app and this service share one database:

  - ``SQLITE_PATH`` set: the single SQLite file the app migrates and writes
    (``files``) and the worker updates (``job_statuses``). Two processes, one
    host, WAL + busy_timeout (docs/sqlite-migration.md §10).
  - ``SQLITE_PATH`` empty: the MongoDB ``certification`` database, exactly as
    before, so the dev stack keeps working without a shared volume.

The ``files`` row shape must stay compatible with the app's ``models/File.js``
schema (bucket/objectName are read by the public /api/verify/[id] route).
"""

import asyncio
import functools
import json
import secrets
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from core.config import settings

PRESIGN_EXPIRY_HOURS = 24
FILE_URL_EXPIRY = timedelta(days=7)

_ensured_buckets: set[str] = set()


def using_sqlite() -> bool:
    """True when this deployment shares the app's SQLite file."""
    return bool(settings.sqlite_path.strip())


# --- MongoDB backend (dev stack) -------------------------------------------
if not using_sqlite():
    from bson import ObjectId
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo_client = AsyncIOMotorClient(settings.mongodb_uri)
    db = mongo_client[settings.mongodb_db_name]
    files_collection = db["files"]
    job_statuses_collection = db["job_statuses"]


# --- SQLite backend (demo stack) -------------------------------------------
# The app owns the schema (lib/db/migrations); this side only reads/writes the
# rows it shares, and never migrates.
def _sqlite_path() -> str:
    return settings.sqlite_path


def _open_sqlite() -> sqlite3.Connection:
    path = _sqlite_path()
    if not Path(path).exists():
        raise FileNotFoundError(
            f"SQLite database {path} does not exist yet; the app must create it first"
        )
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _sqlite_call(fn, *args):
    conn = _open_sqlite()
    try:
        result = fn(conn, *args)
        conn.commit()
        return result
    finally:
        conn.close()


def _new_id() -> str:
    """Same shape as the app's newId(): 4-byte seconds + 16 random hex."""
    return f"{int(time.time()):08x}" + secrets.token_hex(8)


# --- S3 (Alarik) -----------------------------------------------------------
s3_client = boto3.client(
    "s3",
    endpoint_url=settings.storage_endpoint,
    region_name=settings.storage_region,
    aws_access_key_id=settings.storage_access_key,
    aws_secret_access_key=settings.storage_secret_key,
    config=BotoConfig(s3={"addressing_style": "path"}),
)


def _to_public_url(url: str) -> str:
    """Rewrite an internally-signed URL to the public base (browser-reachable)."""
    public_base = settings.storage_public_url.rstrip("/")
    internal_base = settings.storage_endpoint.rstrip("/")
    if public_base and url.startswith(internal_base):
        return public_base + url[len(internal_base):]
    return url


def ensure_bucket(bucket: str) -> None:
    """Create the bucket if it does not exist (cached per process)."""
    if bucket in _ensured_buckets:
        return
    try:
        s3_client.head_bucket(Bucket=bucket)
    except ClientError:
        s3_client.create_bucket(Bucket=bucket)
        print(f"Created bucket: {bucket}")
    _ensured_buckets.add(bucket)


def _presigned_get_url(bucket: str, object_name: str, expiry: timedelta) -> str:
    url = s3_client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": bucket, "Key": object_name},
        ExpiresIn=int(expiry.total_seconds()),
    )
    return _to_public_url(url)


def _as_object_id(value: str | None):
    """Store as ObjectId when possible so Mongoose can hydrate the doc."""
    if value and ObjectId.is_valid(value):
        return ObjectId(value)
    return value


def _get_object_bytes(bucket: str, object_name: str) -> bytes | None:
    """Fetch an object's raw bytes directly over the internal S3 endpoint."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=object_name)
        return response["Body"].read()
    except ClientError as e:
        print(f"Error fetching object {bucket}/{object_name}: {e}")
        return None


def _file_row(conn, file_id: str):
    return conn.execute(
        'SELECT "bucket", "objectName" FROM files WHERE id = ?', (file_id,)
    ).fetchone()


async def get_file_bytes(file_id: str) -> bytes | None:
    """Resolve a File id to its raw bytes for server-side use.

    Reads the object straight from storage via the internal endpoint (no
    presigned URL / public-host rewrite), so the worker can always reach it.
    boto3 is synchronous, so the call runs in a thread executor.
    """
    if not file_id:
        print(f"Invalid file id: {file_id}")
        return None

    loop = asyncio.get_running_loop()

    if using_sqlite():
        try:
            row = await loop.run_in_executor(None, _sqlite_call, _file_row, file_id)
        except Exception as e:  # noqa: BLE001
            print(f"Error looking up file {file_id}: {e}")
            return None
        if row is None:
            print(f"File {file_id} not found in SQLite")
            return None
        bucket, object_name = row["bucket"], row["objectName"]
    else:
        if not ObjectId.is_valid(file_id):
            print(f"Invalid file id: {file_id}")
            return None
        try:
            file_doc = await files_collection.find_one({"_id": ObjectId(file_id)})
        except Exception as e:  # noqa: BLE001
            print(f"Error looking up file {file_id}: {e}")
            return None
        if not file_doc:
            print(f"File {file_id} not found in MongoDB")
            return None
        bucket = file_doc.get("bucket")
        object_name = file_doc.get("objectName")

    if not bucket or not object_name:
        print(f"File {file_id} missing bucket/objectName")
        return None
    return await loop.run_in_executor(None, _get_object_bytes, bucket, object_name)


def _save_pdf_row_sqlite(record: dict, job_id: str) -> str:
    """Upsert the File row keyed on (metadata.job_id, bucket)."""

    def run(conn):
        existing = conn.execute(
            "SELECT id FROM files WHERE json_extract(metadata, '$.job_id') = ? AND bucket = ?",
            (job_id, record["bucket"]),
        ).fetchone()
        now = int(time.time() * 1000)
        payload = (
            record["userId"],
            record["courseId"],
            record["bucket"],
            record["objectName"],
            record["originalName"],
            record["mimeType"],
            record["size"],
            record["presignedUrl"],
            record["expiresAt"],
            record["uploadedAt"],
            json.dumps(record["metadata"], ensure_ascii=False),
        )
        if existing:
            conn.execute(
                'UPDATE files SET "userId" = ?, "courseId" = ?, "bucket" = ?, '
                '"objectName" = ?, "originalName" = ?, "mimeType" = ?, "size" = ?, '
                '"presignedUrl" = ?, "expiresAt" = ?, "uploadedAt" = ?, "metadata" = ?, '
                '"updatedAt" = ? WHERE id = ?',
                (*payload, now, existing["id"]),
            )
            return existing["id"]

        file_id = _new_id()
        conn.execute(
            'INSERT INTO files (id, "userId", "courseId", "bucket", "objectName", '
            '"originalName", "title", "alt", "mimeType", "size", "presignedUrl", '
            '"expiresAt", "uploadedAt", "metadata", "createdAt", "updatedAt", "__v") '
            "VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (file_id, *payload, now, now),
        )
        return file_id

    return _sqlite_call(run)


async def upload_pdf_to_storage_and_save_to_db(
    pdf_path: str,
    job_id: str,
    job_type: str,
    course_code: str,
    user_id: str,
    course_id: str | None = None,
) -> str | None:
    """Upload a generated PDF to Alarik and register it in the shared database.

    Returns the File id (as string) or None on failure.
    """
    try:
        if job_type == "certificate":
            bucket = settings.certificate_bucket
            object_name = f"{course_code}/{Path(pdf_path).name}"
        else:
            raise ValueError(f"Unknown job_type: {job_type}")

        ensure_bucket(bucket)
        # boto3 is synchronous; keep the blocking upload off the event loop so
        # a slow Alarik cannot stall heartbeats, webhook timers, or acks.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            functools.partial(
                s3_client.upload_file,
                pdf_path,
                bucket,
                object_name,
                ExtraArgs={"ContentType": "application/pdf"},
            ),
        )

        record = {
            "bucket": bucket,
            "objectName": object_name,
            "originalName": Path(pdf_path).name,
            "mimeType": "application/pdf",
            "size": Path(pdf_path).stat().st_size,
            "presignedUrl": _presigned_get_url(bucket, object_name, FILE_URL_EXPIRY),
            "metadata": {"job_id": job_id, "type": job_type},
        }
        expires_at = datetime.now(tz=UTC) + FILE_URL_EXPIRY
        uploaded_at = datetime.now(tz=UTC)

        if using_sqlite():
            row = {
                **record,
                "userId": user_id,
                "courseId": course_id,
                "expiresAt": int(expires_at.timestamp() * 1000),
                "uploadedAt": int(uploaded_at.timestamp() * 1000),
            }
            file_id = await loop.run_in_executor(None, _save_pdf_row_sqlite, row, job_id)
        else:
            file_record = {
                **record,
                "userId": _as_object_id(user_id),
                "courseId": _as_object_id(course_id),
                "expiresAt": expires_at,
                "uploadedAt": uploaded_at,
            }
            # Upsert keyed on the job id so a redelivered/retried job replaces
            # its record instead of creating a duplicate certificate File row.
            result = await files_collection.update_one(
                {"metadata.job_id": job_id, "bucket": bucket},
                {"$set": file_record},
                upsert=True,
            )
            if result.upserted_id:
                file_id = str(result.upserted_id)
            else:
                existing = await files_collection.find_one(
                    {"metadata.job_id": job_id, "bucket": bucket}, {"_id": 1}
                )
                file_id = str(existing["_id"]) if existing else None

        print(f"PDF uploaded to storage and saved to the database with ID: {file_id}")
        return file_id
    except Exception as e:  # noqa: BLE001
        print(f"Failed to upload/save PDF for job {job_id}: {e}")
        return None


# --- Job status persistence ---
def _upsert_job_status_sqlite(job_id: str, status: str, payload: str) -> None:
    def run(conn):
        now = int(time.time() * 1000)
        conn.execute(
            "INSERT INTO job_statuses (job_id, status, payload, createdAt, updatedAt) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET status = excluded.status, "
            "payload = excluded.payload, updatedAt = excluded.updatedAt",
            (job_id, status, payload, now, now),
        )

    _sqlite_call(run)


async def upsert_job_status_in_db(job_id: str, status_data: dict) -> None:
    status = str(status_data.get("status") or "pending")
    try:
        if using_sqlite():
            payload = {k: v for k, v in status_data.items() if k != "status"}
            await asyncio.get_running_loop().run_in_executor(
                None,
                _upsert_job_status_sqlite,
                job_id,
                status,
                json.dumps(payload, ensure_ascii=False, default=str),
            )
        else:
            await job_statuses_collection.update_one(
                {"job_id": job_id},
                {
                    "$set": status_data,
                    "$setOnInsert": {"createdAt": datetime.now(tz=UTC)},
                },
                upsert=True,
            )
        print(f"Upserted status for job {job_id} to the database: {status}")
    except Exception as e:  # noqa: BLE001
        print(f"Error upserting job status for {job_id}: {e}")


def _read_job_status_sqlite(job_id: str) -> dict | None:
    def run(conn):
        return conn.execute(
            "SELECT status, payload FROM job_statuses WHERE job_id = ?", (job_id,)
        ).fetchone()

    row = _sqlite_call(run)
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    return {**payload, "status": row["status"]}


async def get_job_status_from_db(job_id: str) -> dict | None:
    try:
        if using_sqlite():
            return await asyncio.get_running_loop().run_in_executor(
                None, _read_job_status_sqlite, job_id
            )
        status_doc = await job_statuses_collection.find_one({"job_id": job_id})
        if status_doc:
            status_doc.pop("_id", None)
        return status_doc
    except Exception as e:  # noqa: BLE001
        print(f"Error fetching job status for {job_id}: {e}")
        return None


async def bulk_sync_redis_to_db(redis_client) -> int:
    """Scan Redis for job statuses and bulk-upsert them into the database."""
    updated_count = 0
    try:
        print("Starting periodic Redis to database sync...")
        cursor = "0"
        while True:
            cursor, keys = await redis_client.scan(
                cursor=cursor, match="job_status:*", count=100
            )
            if keys:
                statuses = await redis_client.mget(keys)
                for key, status_json in zip(keys, statuses, strict=True):
                    if not status_json:
                        continue
                    job_id = key.split(":")[-1]
                    await upsert_job_status_in_db(job_id, json.loads(status_json))
                    updated_count += 1
            if cursor == 0:
                break
        print(f"Sync complete. Synced {updated_count} job statuses.")
        return updated_count
    except Exception as e:  # noqa: BLE001
        print(f"Error during Redis to database sync: {e}")
        return 0


# Backwards-compatible alias: the Mongo-only name is referenced by older
# deployments' entrypoints.
bulk_sync_redis_to_mongo = bulk_sync_redis_to_db
