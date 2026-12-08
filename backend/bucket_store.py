"""Temporary-file bridge between the browser SQLite database and a Hugging Face Bucket."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
from pathlib import Path

BUCKET_ID = os.environ.get("HF_BUCKET_ID", "Gletrix/G1_db").strip()
REMOTE_DB = os.environ.get("HF_BUCKET_DB_PATH", "tzone.sqlite3").strip()
REMOTE_BACKUP = "tzone.previous.sqlite3"
MAX_DB_BYTES = 32 * 1024 * 1024
_LOCK = threading.RLock()


class BucketStoreError(RuntimeError):
    """Safe, user-facing bucket storage error."""


def _credentials():
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise BucketStoreError("HF_TOKEN is not configured on the backend.")
    if not BUCKET_ID or "/" not in BUCKET_ID or not REMOTE_DB:
        raise BucketStoreError("Hugging Face bucket configuration is invalid.")
    return token


def _download(remote_path: str, local_path: Path, token: str) -> None:
    from huggingface_hub import download_bucket_files
    download_bucket_files(BUCKET_ID, files=[(remote_path, str(local_path))], token=token)


def read_database() -> bytes:
    token = _credentials()
    with _LOCK, tempfile.TemporaryDirectory(prefix="tzone-hf-") as folder:
        target = Path(folder) / "tzone.sqlite3"
        try:
            _download(REMOTE_DB, target, token)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) == 404:
                raise FileNotFoundError("The Tzone database has not been created yet.") from exc
            raise BucketStoreError("Could not download the Tzone database from Hugging Face.") from exc
        data = target.read_bytes()
        if len(data) > MAX_DB_BYTES:
            raise BucketStoreError("The stored Tzone database exceeds the allowed size.")
        return data


def _validate_sqlite(path: Path) -> None:
    if path.stat().st_size < 16 or path.read_bytes()[:16] != b"SQLite format 3\\x00":
        raise ValueError("Uploaded content is not a SQLite database.")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise ValueError("SQLite integrity check failed.")
    finally:
        connection.close()


def write_database(data: bytes) -> None:
    if not isinstance(data, bytes) or len(data) < 16 or len(data) > MAX_DB_BYTES:
        raise ValueError("Database upload must be between 16 bytes and 32 MB.")
    token = _credentials()
    from huggingface_hub import batch_bucket_files

    with _LOCK, tempfile.TemporaryDirectory(prefix="tzone-hf-") as folder:
        root = Path(folder)
        latest = root / "tzone.sqlite3"
        previous = root / "previous.sqlite3"
        latest.write_bytes(data)
        _validate_sqlite(latest)

        uploads = []
        try:
            _download(REMOTE_DB, previous, token)
            uploads.append((str(previous), REMOTE_BACKUP))
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 404:
                raise BucketStoreError("Could not preserve the previous Tzone database.") from exc

        uploads.append((str(latest), REMOTE_DB))
        try:
            batch_bucket_files(BUCKET_ID, add=uploads, token=token)
        except Exception as exc:
            raise BucketStoreError("Could not upload the Tzone database to Hugging Face.") from exc
