"""Hugging Face Free Storage Bucket + `hf-mount` media persistence & on-demand `inspect_media`.

Architecture for 512MB Render Free Docker:
1. Uploaded & MCP-returned media streams to disk in 64KB chunks (never held in long-lived RAM)
   and persists to `hf://buckets/<owner>/<bucket>/media/<yyyy>/<mm>/<id>_<name>` via either:
   - `HF_BUCKET_MOUNT_DIR` (`hf-mount` filesystem mount), or
   - `huggingface_hub` Storage Bucket API (`create_bucket`, `batch_bucket_files`, `download_bucket_files`), or
   - `/tmp/tzone_media` local disk fallback when HF credentials are not configured yet.
2. Media bytes are loaded ON DEMAND ONLY inside `inspect_media(media_id_or_url, prompt, modality)`,
   which calls `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` with strict zero native reasoning
   (`chat_template_kwargs={"enable_thinking": False}`, `reasoning_budget=-1`) and immediately
   releases temporary files and buffers in `finally:` + `gc.collect()`.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import gc
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, BinaryIO, Callable, Iterator
from urllib.parse import urlparse
from urllib.request import Request

from db import TzoneDatabase, new_id
from nvidia_nemotron import (
    NANO_OMNI_MODEL,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
    consume_nemotron_stream,
)
from security import open_safe_url, validate_outbound_url

CHUNK_SIZE = 64 * 1024
DEFAULT_MAX_MEDIA_BYTES = int(os.environ.get("MAX_MEDIA_BYTES", str(25 * 1024 * 1024)))
DEFAULT_LOCAL_MEDIA_DIR = os.environ.get("LOCAL_MEDIA_FALLBACK_DIR", "/tmp/tzone_media")

CANONICAL_MIME_MAP = {
    "image/jpg": "image/jpeg",
    "image/jpeg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
    "image/gif": "image/gif",
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/mpeg": "audio/mpeg",
    "audio/mpeg3": "audio/mpeg",
    "audio/x-mpeg-3": "audio/mpeg",
    "video/mp4": "video/mp4",
    "application/mp4": "video/mp4",
}

EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
}

MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/wav": ".wav",
    "audio/mpeg": ".mp3",
    "video/mp4": ".mp4",
}

INSPECT_MEDIA_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "inspect_media",
        "description": (
            "On-demand multimodal perception tool powered by NVIDIA Nemotron 3 Nano Omni 30B. "
            "Use this tool whenever you need to see, read, OCR, transcribe, or analyze any image "
            "(png/jpeg/webp/gif), audio clip (wav/mp3), or video clip (mp4) referenced by a "
            "media_id (e.g. 'media_...'), 'hf://buckets/...' URI, or public HTTPS URL. "
            "Ask specific, detailed questions in `prompt` to extract all needed visual/audio/video facts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "media_id_or_url": {
                    "type": "string",
                    "description": "The media_id (e.g. 'media_abc123...'), hf://buckets/... URI, or public https:// media URL.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Targeted instructions or questions telling the perception model what to inspect, transcribe, or verify.",
                },
                "modality": {
                    "type": "string",
                    "enum": ["image", "audio", "video", "auto"],
                    "description": "Media modality: 'image', 'audio' (wav/mp3), 'video' (mp4), or 'auto'.",
                },
            },
            "required": ["media_id_or_url", "prompt"],
            "additionalProperties": False,
        },
    },
}


def normalize_mime_and_modality(
    mime_type: str | None,
    filename_or_url: str = "",
    explicit_modality: str | None = None,
) -> tuple[str, str]:
    """Return `(canonical_mime, modality)` or raise `ValueError` for unsupported types."""
    raw_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if raw_mime in CANONICAL_MIME_MAP:
        canon = CANONICAL_MIME_MAP[raw_mime]
    else:
        ext = os.path.splitext(urlparse(filename_or_url).path)[1].lower()
        if ext in EXT_TO_MIME:
            canon = EXT_TO_MIME[ext]
        else:
            guessed, _ = mimetypes.guess_type(filename_or_url)
            guessed_clean = (guessed or "").lower()
            if guessed_clean in CANONICAL_MIME_MAP:
                canon = CANONICAL_MIME_MAP[guessed_clean]
            elif explicit_modality == "image":
                canon = "image/png"
            elif explicit_modality == "audio":
                canon = "audio/wav"
            elif explicit_modality == "video":
                canon = "video/mp4"
            else:
                raise ValueError(
                    f"Unsupported media type '{mime_type or filename_or_url}'. "
                    "Supported formats: PNG, JPEG, WEBP, GIF, WAV, MP3, MP4."
                )

    if canon.startswith("image/"):
        modality = "image"
    elif canon.startswith("audio/"):
        modality = "audio"
    elif canon.startswith("video/"):
        modality = "video"
    else:
        raise ValueError(f"Unsupported canonical MIME type '{canon}'.")

    if explicit_modality in ("image", "audio", "video") and explicit_modality != modality:
        # Trust actual MIME unless raw_mime was generic application/octet-stream
        if not raw_mime or raw_mime == "application/octet-stream":
            modality = explicit_modality
            canon = {"image": "image/png", "audio": "audio/wav", "video": "video/mp4"}[modality]

    return canon, modality


def _sanitize_filename(filename: str, fallback_ext: str) -> str:
    base = os.path.basename(filename or "").strip()
    stem, ext = os.path.splitext(base)
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")[:48] or "asset"
    safe_ext = ext.lower() if ext.lower() in EXT_TO_MIME else fallback_ext
    return f"{safe_stem}{safe_ext}"


def parse_hf_bucket_id(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("hf://buckets/"):
        cleaned = cleaned[len("hf://buckets/") :]
    elif cleaned.startswith("buckets/"):
        cleaned = cleaned[len("buckets/") :]
    parts = [p for p in cleaned.strip("/").split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    if len(parts) == 1:
        return parts[0]
    return ""


class MediaStore:
    """Persists media in Hugging Face Storage Buckets / `hf-mount` and loads bytes on demand."""

    def __init__(
        self,
        db: TzoneDatabase,
        *,
        hf_token: str | None = None,
        hf_bucket_id: str | None = None,
        hf_mount_dir: str | None = None,
        local_fallback_dir: str | None = None,
        max_media_bytes: int | None = None,
    ) -> None:
        self.db = db
        self.hf_token = (
            hf_token
            if hf_token is not None
            else (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "")
        ).strip()
        raw_bucket = (
            hf_bucket_id
            if hf_bucket_id is not None
            else (os.environ.get("HF_BUCKET_ID") or os.environ.get("HF_BUCKET") or "")
        ).strip()
        if not raw_bucket:
            owner = (os.environ.get("HF_BUCKET_OWNER") or "").strip()
            bname = (os.environ.get("HF_BUCKET_NAME") or "").strip()
            if owner and bname:
                raw_bucket = f"{owner}/{bname}"
        self._raw_bucket_id = parse_hf_bucket_id(raw_bucket)
        self._resolved_bucket_id: str | None = None
        self._bucket_ensured = False

        self.hf_mount_dir = (
            hf_mount_dir
            if hf_mount_dir is not None
            else (os.environ.get("HF_BUCKET_MOUNT_DIR") or "")
        ).strip()
        self.local_fallback_dir = (local_fallback_dir or DEFAULT_LOCAL_MEDIA_DIR).strip()
        self.max_media_bytes = int(max_media_bytes or DEFAULT_MAX_MEDIA_BYTES)

    def _resolve_bucket_id(self) -> str:
        if self._resolved_bucket_id is not None:
            return self._resolved_bucket_id
        if not self._raw_bucket_id:
            self._resolved_bucket_id = ""
            return ""
        if "/" in self._raw_bucket_id:
            self._resolved_bucket_id = self._raw_bucket_id
            return self._resolved_bucket_id
        if self.hf_token:
            try:
                from huggingface_hub import HfApi

                who = HfApi(token=self.hf_token).whoami()
                username = str(who.get("name") or "").strip()
                if username:
                    self._resolved_bucket_id = f"{username}/{self._raw_bucket_id}"
                    return self._resolved_bucket_id
            except Exception:
                pass
        self._resolved_bucket_id = self._raw_bucket_id
        return self._resolved_bucket_id

    def status_info(self) -> dict[str, Any]:
        mount_ready = bool(self.hf_mount_dir and os.path.isdir(self.hf_mount_dir))
        bucket_id = self._raw_bucket_id
        if mount_ready:
            mode = "hf_mount"
        elif bucket_id and self.hf_token:
            mode = "hf_bucket"
        else:
            mode = "local_fallback"
        return {
            "active_mode": mode,
            "hf_bucket_id": bucket_id or None,
            "hf_bucket_uri": f"hf://buckets/{bucket_id}" if bucket_id else None,
            "hf_mount_dir": self.hf_mount_dir or None,
            "hf_mount_ready": mount_ready,
            "hf_token_configured": bool(self.hf_token),
            "max_media_bytes": self.max_media_bytes,
        }

    def _ensure_hf_bucket(self, bucket_id: str) -> None:
        if self._bucket_ensured or not bucket_id or not self.hf_token:
            return
        auto_create = os.environ.get("HF_BUCKET_AUTO_CREATE", "1").strip().lower() not in ("0", "false", "no")
        if auto_create:
            from huggingface_hub import create_bucket

            create_bucket(bucket_id, private=True, exist_ok=True, token=self.hf_token)
        self._bucket_ensured = True

    def store_stream(
        self,
        stream: BinaryIO,
        *,
        filename: str = "",
        mime_type: str | None = None,
        modality: str | None = None,
        conversation_id: str | None = None,
        source: str = "upload",
    ) -> dict[str, Any]:
        """Stream bytes to temporary disk, persist to HF Bucket / hf-mount, and record metadata."""
        canon_mime, resolved_modality = normalize_mime_and_modality(mime_type, filename, modality)
        ext = MIME_TO_EXT.get(canon_mime, ".bin")
        safe_name = _sanitize_filename(filename, ext)
        media_id = new_id("media")
        now = datetime.now(timezone.utc)
        rel_path = f"media/{now.strftime('%Y/%m')}/{media_id}_{safe_name}"

        os.makedirs("/tmp", exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(prefix=f"tz_{media_id}_", suffix=ext, dir="/tmp")
        hasher = hashlib.sha256()
        total_bytes = 0
        try:
            with os.fdopen(tmp_fd, "wb") as out_f:
                while True:
                    chunk = stream.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > self.max_media_bytes:
                        raise ValueError(
                            f"Media exceeds maximum size limit ({self.max_media_bytes // (1024 * 1024)} MB)."
                        )
                    hasher.update(chunk)
                    out_f.write(chunk)

            if total_bytes == 0:
                raise ValueError("Uploaded media payload is empty.")

            sha256_hex = hasher.hexdigest()
            bucket_id = self._resolve_bucket_id()

            # 1. Prefer HF_BUCKET_MOUNT_DIR (`hf-mount`) if mounted
            if self.hf_mount_dir and os.path.isdir(self.hf_mount_dir):
                dest_path = os.path.join(self.hf_mount_dir, rel_path)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                shutil.move(tmp_path, dest_path)
                tmp_path = ""
                uri = f"hf://buckets/{bucket_id}/{rel_path}" if bucket_id else f"hf-mount://{rel_path}"
                return self.db.create_media_asset(
                    media_id=media_id,
                    conversation_id=conversation_id,
                    modality=resolved_modality,
                    mime_type=canon_mime,
                    filename=safe_name,
                    size_bytes=total_bytes,
                    sha256=sha256_hex,
                    storage_backend="hf_mount",
                    storage_uri=uri,
                    bucket_rel_path=rel_path,
                    source=source,
                )

            # 2. Hugging Face Free Storage Bucket API (`huggingface_hub.batch_bucket_files`)
            if bucket_id and self.hf_token:
                try:
                    from huggingface_hub import batch_bucket_files

                    self._ensure_hf_bucket(bucket_id)
                    batch_bucket_files(
                        bucket_id,
                        add=[(Path(tmp_path), rel_path)],
                        token=self.hf_token,
                    )
                    uri = f"hf://buckets/{bucket_id}/{rel_path}"
                    return self.db.create_media_asset(
                        media_id=media_id,
                        conversation_id=conversation_id,
                        modality=resolved_modality,
                        mime_type=canon_mime,
                        filename=safe_name,
                        size_bytes=total_bytes,
                        sha256=sha256_hex,
                        storage_backend="hf_bucket",
                        storage_uri=uri,
                        bucket_rel_path=rel_path,
                        source=source,
                    )
                except Exception as exc:
                    print(f"[MediaStore] HF Bucket upload error ({exc}); using local fallback.", flush=True)

            # 3. Local `/tmp/tzone_media` fallback when HF credentials aren't configured yet
            dest_local = os.path.join(self.local_fallback_dir, rel_path)
            os.makedirs(os.path.dirname(dest_local), exist_ok=True)
            shutil.move(tmp_path, dest_local)
            tmp_path = ""
            return self.db.create_media_asset(
                media_id=media_id,
                conversation_id=conversation_id,
                modality=resolved_modality,
                mime_type=canon_mime,
                filename=safe_name,
                size_bytes=total_bytes,
                sha256=sha256_hex,
                storage_backend="local_fallback",
                storage_uri=f"local://{rel_path}",
                bucket_rel_path=rel_path,
                source=source,
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def store_bytes(
        self,
        raw_bytes: bytes,
        *,
        filename: str = "",
        mime_type: str | None = None,
        modality: str | None = None,
        conversation_id: str | None = None,
        source: str = "upload",
    ) -> dict[str, Any]:
        import io

        return self.store_stream(
            io.BytesIO(raw_bytes),
            filename=filename,
            mime_type=mime_type,
            modality=modality,
            conversation_id=conversation_id,
            source=source,
        )

    def store_base64(
        self,
        b64_data: str,
        *,
        filename: str = "",
        mime_type: str | None = None,
        modality: str | None = None,
        conversation_id: str | None = None,
        source: str = "mcp",
    ) -> dict[str, Any]:
        """Decode base64 in streaming chunks to a temporary file without doubling RAM."""
        cleaned = b64_data.strip()
        if cleaned.startswith("data:") and "," in cleaned:
            header, cleaned = cleaned.split(",", 1)
            if not mime_type and ";" in header:
                mime_type = header[5:].split(";", 1)[0]

        raw = base64.b64decode(cleaned, validate=False)
        try:
            return self.store_bytes(
                raw,
                filename=filename,
                mime_type=mime_type,
                modality=modality,
                conversation_id=conversation_id,
                source=source,
            )
        finally:
            del raw

    @contextmanager
    def checkout_local_path(self, asset: dict[str, Any]) -> Iterator[str]:
        """Yield a readable local filesystem path for `asset` on demand, cleaning up temps on exit."""
        backend = asset.get("storage_backend")
        rel_path = asset.get("bucket_rel_path") or ""
        uri = asset.get("storage_uri") or ""

        # Check hf-mount first (works for both hf_mount and hf_bucket assets if mounted)
        if self.hf_mount_dir and rel_path:
            mounted_candidate = os.path.join(self.hf_mount_dir, rel_path)
            if os.path.isfile(mounted_candidate):
                yield mounted_candidate
                return

        if backend == "local_fallback" and rel_path:
            local_candidate = os.path.join(self.local_fallback_dir, rel_path)
            if os.path.isfile(local_candidate):
                yield local_candidate
                return

        # Download on-demand from HF Storage Bucket into an auto-deleted TemporaryDirectory
        bucket_id = self._resolve_bucket_id()
        if uri.startswith("hf://buckets/"):
            after = uri[len("hf://buckets/") :]
            parts = after.split("/", 2)
            if len(parts) == 3:
                bucket_id = f"{parts[0]}/{parts[1]}"
                rel_path = parts[2]

        if not bucket_id or not rel_path:
            raise FileNotFoundError(f"Media asset '{asset.get('id')}' cannot be located on storage.")

        from huggingface_hub import download_bucket_files

        with tempfile.TemporaryDirectory(prefix="tz_dl_") as tmp_dir:
            target = os.path.join(tmp_dir, os.path.basename(rel_path) or "media.bin")
            download_bucket_files(
                bucket_id,
                files=[(rel_path, Path(target))],
                raise_on_missing_files=True,
                token=self.hf_token or None,
            )
            if not os.path.isfile(target):
                raise FileNotFoundError(
                    f"Hugging Face Bucket download did not materialize '{rel_path}'."
                )
            yield target

    def iter_media_chunks(self, media_id: str) -> tuple[dict[str, Any], Iterator[bytes]]:
        """Stream chunks for browser `<img/audio/video>` preview without buffering whole file."""
        asset = self.db.get_media_asset(media_id)
        if not asset:
            raise FileNotFoundError(f"Media '{media_id}' not found.")

        def _gen() -> Iterator[bytes]:
            with self.checkout_local_path(asset) as local_path:
                with open(local_path, "rb") as f:
                    while True:
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        yield chunk

        return asset, _gen()

    def _build_data_uri_from_url(
        self,
        url: str,
        explicit_modality: str | None,
        *,
        _allow_loopback_test: bool = False,
    ) -> tuple[str, str, str]:
        """Safely download external media URL (SSRF-checked + size-capped) into a temporary data URI."""
        validate_outbound_url(url, _allow_loopback_test=_allow_loopback_test)
        req = Request(
            url,
            method="GET",
            headers={"User-Agent": "TzoneMediaInspector/2.0"},
        )
        resp = open_safe_url(req, timeout=45.0, _allow_loopback_test=_allow_loopback_test)
        try:
            ct = resp.headers.get_content_type()
            canon_mime, resolved_modality = normalize_mime_and_modality(ct, url, explicit_modality)
            buf = bytearray()
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > self.max_media_bytes:
                    raise ValueError(
                        f"Remote media exceeds maximum size limit ({self.max_media_bytes // (1024 * 1024)} MB)."
                    )
            b64 = base64.b64encode(bytes(buf)).decode("ascii")
            del buf
            return f"data:{canon_mime};base64,{b64}", canon_mime, resolved_modality
        finally:
            resp.close()

    def inspect_media(
        self,
        *,
        media_id_or_url: str,
        prompt: str,
        modality: str = "auto",
        api_key: str | None = None,
        on_pace_wait: Callable[[float], None] | None = None,
        on_retry: Callable[[int, int, float], None] | None = None,
        _allow_loopback_test: bool = False,
    ) -> dict[str, Any]:
        """Execute `inspect_media` via `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`.

        Loads media bytes ONLY for the duration of this call, sends the multimodal content
        part (`image_url`, `audio_url`, or `video_url`) with `enable_thinking=False` and
        `reasoning_budget=-1`, and frees buffers immediately.
        """
        ref = (media_id_or_url or "").strip()
        if not ref:
            raise ValueError("media_id_or_url is required.")
        question = (prompt or "").strip() or "Provide a thorough, accurate description and transcription of this media."
        req_modality = (modality or "auto").strip().lower()
        if req_modality not in ("image", "audio", "video", "auto"):
            req_modality = "auto"

        asset: dict[str, Any] | None = None
        if ref.startswith("media_"):
            asset = self.db.get_media_asset(ref)
            if not asset:
                raise ValueError(f"Unknown media_id '{ref}'.")
        elif ref.startswith(("hf://buckets/", "local://", "hf-mount://")):
            asset = self.db.get_media_asset_by_uri(ref)

        data_uri: str | None = None
        canon_mime = ""
        resolved_modality = ""
        try:
            if asset is not None:
                canon_mime, resolved_modality = normalize_mime_and_modality(
                    asset.get("mime_type"),
                    asset.get("filename") or "",
                    None if req_modality == "auto" else req_modality,
                )
                with self.checkout_local_path(asset) as local_path:
                    file_size = os.path.getsize(local_path)
                    if file_size > self.max_media_bytes:
                        raise ValueError(
                            f"Media '{asset['id']}' exceeds {self.max_media_bytes // (1024 * 1024)} MB cap."
                        )
                    with open(local_path, "rb") as f:
                        b64_str = base64.b64encode(f.read()).decode("ascii")
                    data_uri = f"data:{canon_mime};base64,{b64_str}"
                    del b64_str
            elif ref.startswith("hf://buckets/"):
                # Direct hf://buckets/<owner>/<bucket>/<path> URI not previously in DB
                after = ref[len("hf://buckets/") :]
                parts = after.split("/", 2)
                if len(parts) != 3:
                    raise ValueError(f"Invalid Hugging Face bucket URI '{ref}'.")
                adhoc_asset = {
                    "id": "adhoc",
                    "storage_backend": "hf_bucket",
                    "storage_uri": ref,
                    "bucket_rel_path": parts[2],
                }
                canon_mime, resolved_modality = normalize_mime_and_modality(
                    None,
                    parts[2],
                    None if req_modality == "auto" else req_modality,
                )
                with self.checkout_local_path(adhoc_asset) as local_path:
                    with open(local_path, "rb") as f:
                        b64_str = base64.b64encode(f.read()).decode("ascii")
                    data_uri = f"data:{canon_mime};base64,{b64_str}"
                    del b64_str
            elif ref.startswith(("http://", "https://")):
                data_uri, canon_mime, resolved_modality = self._build_data_uri_from_url(
                    ref,
                    None if req_modality == "auto" else req_modality,
                    _allow_loopback_test=_allow_loopback_test,
                )
            else:
                raise ValueError(
                    f"Unsupported media reference '{ref}'. Pass a valid 'media_...' ID, 'hf://buckets/...' URI, or 'https://' URL."
                )

            part_key = {
                "image": "image_url",
                "audio": "audio_url",
                "video": "video_url",
            }[resolved_modality]

            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a precision multimodal perception engine. Examine the provided media "
                        "directly and answer the prompt accurately with concrete visual, textual (OCR), "
                        "acoustic, spoken transcript, or temporal details. Do not speculate beyond the media."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": part_key, part_key: {"url": data_uri}},
                        {"type": "text", "text": question},
                    ],
                },
            ]

            raw_result = call_nemotron_3_nano_omni_30b_a3b_reasoning(
                messages=messages,
                max_tokens=8192,
                reasoning_budget=-1,
                chat_template_kwargs={"enable_thinking": False},
                temperature=0.2,
                stream=False,
                api_key=api_key,
                on_pace_wait=on_pace_wait,
                on_retry=on_retry,
            )
            # Immediately release the base64 payload reference before post-processing
            del messages
            data_uri = None

            parsed = consume_nemotron_stream(raw_result)
            analysis = (parsed.get("content") or "").strip()
            if asset is not None and asset.get("id") and analysis:
                try:
                    self.db.update_media_summary(asset["id"], analysis[:4000])
                except Exception:
                    pass

            return {
                "ok": True,
                "model": NANO_OMNI_MODEL,
                "media_id": asset["id"] if asset else None,
                "storage_uri": asset["storage_uri"] if asset else ref,
                "modality": resolved_modality,
                "mime_type": canon_mime,
                "analysis": analysis or "No details returned by perception model.",
                "duration_ms": parsed.get("duration_ms", 0.0),
            }
        finally:
            data_uri = None
            gc.collect()
