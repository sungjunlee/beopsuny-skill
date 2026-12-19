#!/usr/bin/env python3
"""YAML and text-source loading for knowledge manifest ingest."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _load_sibling(module_name: str):
    path = Path(__file__).resolve().parent / f"{module_name}.py"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load sibling {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_validate = _load_sibling("knowledge_manifest_validate")
IngestError = _validate.IngestError

RAW_MAIN_MARKER = "/sungjunlee/beopsuny-knowledge/main/"
# The stable/canary sources in knowledge_manifest.yaml use this HTTPS origin.
AUTHENTICATED_ORIGIN = ("https", "raw.githubusercontent.com", 443)
DEFAULT_MAX_SOURCE_BYTES = 10 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


def _effective_max_bytes(max_bytes: int | None) -> int:
    if max_bytes is None:
        return DEFAULT_MAX_SOURCE_BYTES
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    return max_bytes


def _read_bounded_response(
    response: Any, max_bytes: int, source: str
) -> bytes:
    headers = getattr(response, "headers", None)
    if headers is None:
        info = getattr(response, "info", None)
        headers = info() if callable(info) else None
    if headers is not None:
        raw_length = headers.get("Content-Length")
        if raw_length is not None:
            try:
                declared_length = int(raw_length.strip())
            except (TypeError, ValueError, AttributeError):
                declared_length = None
            if declared_length is not None and declared_length > max_bytes:
                raise ValueError(
                    f"source exceeds maximum size of {max_bytes} bytes: {source}"
                )
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    read_limit = max(1, min(_READ_CHUNK_BYTES, remaining))
    while remaining > 0:
        chunk = response.read(min(read_limit, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise ValueError(
            f"source exceeds maximum size of {max_bytes} bytes: {source}"
        )
    return data


def _read_bounded_local(path: Path, max_bytes: int, source: str) -> bytes:
    try:
        size = path.stat().st_size
    except OSError:
        size = None
    if size is not None and size > max_bytes:
        raise ValueError(
            f"source exceeds maximum size of {max_bytes} bytes: {source}"
        )
    with path.open("rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(
            f"source exceeds maximum size of {max_bytes} bytes: {source}"
        )
    return data


def _local_text_source(path: Path, max_bytes: int, source: str) -> str:
    return _read_bounded_local(path, max_bytes, source).decode("utf-8")


def _allows_credentials(source: str) -> bool:
    try:
        url = urllib.parse.urlsplit(source)
        port = url.port if url.port is not None else 443
        return (
            url.username is None
            and url.password is None
            and (url.scheme, url.hostname, port) == AUTHENTICATED_ORIGIN
        )
    except ValueError:
        # Malformed authorities must never gain credentials.
        return False


def load_yaml(path: Path) -> Any:
    try:
        import yaml  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - helper should explain missing optional parser.
        raise IngestError(
            "PyYAML is required to read knowledge manifest policy"
        ) from exc
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _local_knowledge_source(source: str, knowledge_root: Path) -> Path | None:
    try:
        url = urllib.parse.urlsplit(source)
        port = url.port if url.port is not None else 443
    except ValueError:
        return None
    if (
        url.username is not None
        or url.password is not None
        or (url.scheme, url.hostname, port) != AUTHENTICATED_ORIGIN
        or not url.path.startswith(RAW_MAIN_MARKER)
    ):
        return None
    if url.query or url.fragment:
        raise IngestError(
            f"knowledge source must not include query or fragment: {source}"
        )
    encoded_relative = url.path.removeprefix(RAW_MAIN_MARKER)
    try:
        relative = urllib.parse.unquote(encoded_relative, errors="strict")
    except UnicodeDecodeError as exc:
        raise IngestError(f"invalid percent-encoding in knowledge source: {source}") from exc
    if (
        not relative
        or relative.startswith("/")
        or "\\" in relative
        or "\x00" in relative
        or ".." in relative.split("/")
    ):
        raise IngestError(
            f"invalid relative knowledge source path: {source}"
        )
    root = knowledge_root.resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise IngestError(
            f"knowledge source escapes knowledge_root: {source}"
        ) from exc
    if candidate == root:
        raise IngestError(
            f"knowledge source resolves to knowledge_root itself: {source}"
        )
    return candidate


def read_text_source(
    source: str,
    knowledge_root: Path | None = None,
    max_bytes: int | None = None,
) -> str:
    limit = _effective_max_bytes(max_bytes)
    if knowledge_root:
        local_source = _local_knowledge_source(source, knowledge_root)
        if local_source is not None:
            return _local_text_source(local_source, limit, source)
    if source.startswith("file://"):
        return _local_text_source(
            Path(source.removeprefix("file://")), limit, source
        )
    if re.match(r"https?://", source):
        headers = {"User-Agent": "beopsuny-knowledge-ingest"}
        request = urllib.request.Request(source, headers=headers)
        if _allows_credentials(source):
            token = os.environ.get("BEOPSUNY_KNOWLEDGE_TOKEN") or os.environ.get(
                "GITHUB_TOKEN"
            )
            if token:
                # Even same-origin redirects are anonymous: no later hop may
                # inherit or restore the initial request's credentials.
                request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - configured manifest URL.
                status = getattr(response, "status", 200)
                if status != 200:
                    raise IngestError(f"HTTP {status} for {source}")
                return _read_bounded_response(response, limit, source).decode(
                    "utf-8"
                )
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            raise IngestError(f"failed to fetch {source}: {exc}") from exc
    return _local_text_source(Path(source), limit, source)
