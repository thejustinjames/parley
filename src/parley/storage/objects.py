"""Content storage for source files, prompt payloads and outputs.

Objects are write-once. Writing a key that already exists succeeds only when the
bytes are identical (an idempotent retry); different bytes raise. A hash alone
detects alteration; write-once storage plus MinIO object lock (where configured)
is what prevents it.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Protocol

from ..util import sha256_bytes


class ObjectExistsError(RuntimeError):
    pass


class ObjectIntegrityError(RuntimeError):
    pass


class ObjectStore(Protocol):
    uri_scheme: str

    def put(self, key: str, data: bytes) -> str:
        """Store bytes under key; return their sha256."""

    def get(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...

    def list(self, prefix: str = "") -> list[str]: ...

    def admin_delete(self, key: str) -> None:
        """Privacy/legal deletion. Never called by the ordinary experiment path."""


def _check_key(key: str) -> str:
    if not key or key.startswith("/") or ".." in key.split("/") or "\\" in key:
        raise ValueError(f"invalid object key {key!r}")
    return key


def get_verified(store: ObjectStore, key: str, expected_sha256: str) -> bytes:
    data = store.get(key)
    actual = sha256_bytes(data)
    if actual != expected_sha256:
        raise ObjectIntegrityError(f"{key}: sha256 {actual} != recorded {expected_sha256}")
    return data


class FileObjectStore:
    """Filesystem store for development and tests. Files are made read-only."""

    uri_scheme = "file"

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / _check_key(key)

    def put(self, key: str, data: bytes) -> str:
        path = self._path(key)
        digest = sha256_bytes(data)
        if path.exists():
            if sha256_bytes(path.read_bytes()) == digest:
                return digest
            raise ObjectExistsError(f"object {key!r} exists with different content")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp-" + digest[:12])
        tmp.write_bytes(data)
        try:
            # Exclusive link: fails if another writer won the race.
            os.link(tmp, path)
        except FileExistsError:
            tmp.unlink(missing_ok=True)
            return self.put(key, data)
        tmp.unlink(missing_ok=True)
        os.chmod(path, 0o444)
        return digest

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def list(self, prefix: str = "") -> list[str]:
        out = []
        for p in self.root.rglob("*"):
            if p.is_file() and ".tmp-" not in p.name:
                key = p.relative_to(self.root).as_posix()
                if key.startswith(prefix):
                    out.append(key)
        return sorted(out)

    def admin_delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            os.chmod(path, 0o644)
            path.unlink()


class MinioObjectStore:
    """MinIO / S3-compatible store. Enable bucket versioning and object lock in deployment."""

    uri_scheme = "minio"

    def __init__(self, endpoint: str, access_key: str, secret_key: str, bucket: str, secure: bool = False):
        from minio import Minio  # optional dependency

        self.client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)
        self.bucket = bucket
        if not self.client.bucket_exists(bucket):
            # Object lock can only be enabled when a bucket is created.
            self.client.make_bucket(bucket, object_lock=os.environ.get("MINIO_OBJECT_LOCK", "true").lower() == "true")

    def put(self, key: str, data: bytes) -> str:
        _check_key(key)
        digest = sha256_bytes(data)
        if self.exists(key):
            if sha256_bytes(self.get(key)) == digest:
                return digest
            raise ObjectExistsError(f"object {key!r} exists with different content")
        self.client.put_object(
            self.bucket, key, io.BytesIO(data), len(data), metadata={"x-amz-meta-sha256": digest}
        )
        return digest

    def get(self, key: str) -> bytes:
        resp = self.client.get_object(self.bucket, _check_key(key))
        try:
            return resp.read()
        finally:
            resp.close()
            resp.release_conn()

    def exists(self, key: str) -> bool:
        from minio.error import S3Error

        try:
            self.client.stat_object(self.bucket, _check_key(key))
            return True
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject"):
                return False
            raise

    def list(self, prefix: str = "") -> list[str]:
        return sorted(o.object_name for o in self.client.list_objects(self.bucket, prefix=prefix, recursive=True))

    def admin_delete(self, key: str) -> None:
        self.client.remove_object(self.bucket, _check_key(key))


def object_store_from_env() -> ObjectStore:
    kind = os.environ.get("PARLEY_OBJECT_STORE", "file")
    if kind == "minio":
        return MinioObjectStore(
            endpoint=os.environ["MINIO_ENDPOINT"],
            access_key=os.environ["MINIO_ACCESS_KEY"],
            secret_key=os.environ["MINIO_SECRET_KEY"],
            bucket=os.environ.get("MINIO_BUCKET", "parley"),
            secure=os.environ.get("MINIO_SECURE", "false").lower() == "true",
        )
    return FileObjectStore(os.environ.get("PARLEY_OBJECT_ROOT", "./var/objects"))
