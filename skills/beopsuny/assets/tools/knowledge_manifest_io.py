#!/usr/bin/env python3
"""JSON, YAML, and text-source loading for knowledge manifest ingest."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import logging
import math
import os
import random
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timezone
from email.utils import parsedate_to_datetime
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
_MAX_RETRY_WAIT = 5.0


def _effective_max_bytes(max_bytes: int | None) -> int:
    if max_bytes is None:
        return DEFAULT_MAX_SOURCE_BYTES
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    return max_bytes


def _response_headers(response: Any) -> Any:
    headers = getattr(response, "headers", None)
    if headers is not None:
        return headers
    info = getattr(response, "info", None)
    return info() if callable(info) else None


def _header_values(headers: Any, name: str) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
    else:
        getter = getattr(headers, "get", None)
        values = getter(name) if callable(getter) else None
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        values = [values]
    elif not isinstance(values, (list, tuple)):
        values = [values]
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, bytes):
            result.append(value.decode("latin-1"))
        else:
            result.append(str(value))
    return result


def _parse_content_length(headers: Any, source: str) -> int | None:
    values = _header_values(headers, "Content-Length")
    if not values:
        return None
    lengths: set[int] = set()
    for value in values:
        for token in value.split(","):
            token = token.strip()
            if not token or not token.isascii() or not token.isdigit():
                raise ValueError(
                    f"invalid Content-Length header for {source}: {value!r}"
                )
            try:
                lengths.add(int(token))
            except ValueError as exc:
                raise ValueError(
                    f"invalid Content-Length header for {source}: {value!r}"
                ) from exc
    if len(lengths) != 1:
        raise ValueError(
            f"conflicting Content-Length headers for {source}: {sorted(lengths)}"
        )
    return next(iter(lengths))


def _is_chunked(headers: Any) -> bool:
    for value in _header_values(headers, "Transfer-Encoding"):
        for token in value.split(","):
            if token.strip().lower() == "chunked":
                return True
    return False


def _read_bounded_stream(stream: Any, max_bytes: int, source: str) -> bytes:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = stream.read(min(_READ_CHUNK_BYTES, remaining))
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


def _read_bounded_body(
    stream: Any, headers: Any, max_bytes: int, source: str
) -> bytes:
    """Read one HTTP body under the cap, validating its declared length."""
    declared_length = _parse_content_length(headers, source)
    if declared_length is not None and declared_length > max_bytes:
        raise ValueError(
            f"source exceeds maximum size of {max_bytes} bytes: {source}"
        )
    data = _read_bounded_stream(stream, max_bytes, source)
    if (
        declared_length is not None
        and not _is_chunked(headers)
        and len(data) < declared_length
    ):
        raise ValueError(
            f"incomplete response body for {source}: "
            f"expected {declared_length} bytes, got {len(data)}"
        )
    return data


def _read_bounded_response(
    response: Any, max_bytes: int, source: str
) -> bytes:
    return _read_bounded_body(
        response, _response_headers(response), max_bytes, source
    )


def _read_bounded_local(path: Path, max_bytes: int, source: str) -> bytes:
    try:
        info = path.stat()
    except OSError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"source is not a regular file: {source}")
        if info.st_size > max_bytes:
            raise ValueError(
                f"source exceeds maximum size of {max_bytes} bytes: {source}"
            )
    flags = os.O_RDONLY
    flags |= getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"source is not a regular file: {source}")
        if info.st_size > max_bytes:
            raise ValueError(
                f"source exceeds maximum size of {max_bytes} bytes: {source}"
            )
        with os.fdopen(fd, "rb", buffering=0) as handle:
            fd = -1
            data = _read_bounded_stream(handle, max_bytes, source)
    finally:
        if fd != -1:
            os.close(fd)
    return data


def _local_text_source(path: Path, max_bytes: int, source: str) -> str:
    text = _read_bounded_local(path, max_bytes, source).decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


class _ValidatedRedirectBody(io.BytesIO):
    """Replay an already validated redirect body; closing releases the response."""

    def __init__(self, data: bytes, response: Any):
        super().__init__(data)
        self._response = response

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._response.close()


class _BoundedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Hold every redirect hop's body to the same checks as the final response."""

    def __init__(self, max_bytes: int, source: str):
        super().__init__()
        self.max_bytes = max_bytes
        self.source = source

    def http_error_302(self, req, fp, code, msg, headers):
        # Validate before following: urllib would otherwise drain the hop's
        # body unbounded and silently accept a truncated one.
        try:
            data = _read_bounded_body(fp, headers, self.max_bytes, self.source)
        except Exception:
            fp.close()
            raise
        body = _ValidatedRedirectBody(data, fp)
        try:
            return super().http_error_302(req, body, code, msg, headers)
        except Exception:
            body.close()
            raise

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_ORIGINAL_URLOPEN = urllib.request.urlopen


def _open_bounded_url(request: urllib.request.Request, max_bytes: int, source: str):
    # Callers may inject a replacement urlopen to supply their own transport.
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen(request, timeout=10)
    opener = urllib.request.build_opener(
        _BoundedRedirectHandler(max_bytes, source)
    )
    return opener.open(request, timeout=10)


def _retry_after_seconds(headers: Any) -> float:
    values = _header_values(headers, "Retry-After")
    if len(values) != 1:
        return 0.0
    value = values[0].strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0.0


def _open_with_retry(request: urllib.request.Request, limit: int, source: str) -> bytes:
    for attempt in range(3):
        retry_after = 0.0
        try:
            # urllib tracks redirect history on the request. Start each GET fresh.
            with _open_bounded_url(copy.copy(request), limit, source) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise IngestError(f"HTTP {status} for {source}")
                return _read_bounded_response(response, limit, source)
        except (urllib.error.URLError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                if exc.code != 429 and not 500 <= exc.code < 600:
                    raise
                retry_after = _retry_after_seconds(exc.headers)
                reason = f"HTTP {exc.code}"
            else:
                if isinstance(exc, urllib.error.URLError) and not isinstance(exc.reason, TimeoutError):
                    raise
                reason = "timeout"
            if attempt == 2 or request.get_method() != "GET":
                raise
        backoff = 0.25 * 2**attempt + random.uniform(0, 0.1)
        wait = min(_MAX_RETRY_WAIT, max(backoff, retry_after))
        logging.getLogger(__name__).warning(
            "GET failed (%s), retry %d/2 in %.2fs", reason, attempt + 1, wait
        )
        time.sleep(wait)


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


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number: {token}")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            label = repr(key)
            if len(label) > 120:
                label = label[:117] + "..."
            raise ValueError(f"duplicate JSON key: {label}")
        result[key] = value
    return result


def loads_strict_json(raw_text: str) -> Any:
    return json.loads(
        raw_text.removeprefix("\ufeff"),
        parse_float=_finite_float,
        parse_constant=_reject_constant,
        object_pairs_hook=_unique_object,
    )


def load_yaml(path: Path) -> Any:
    try:
        import yaml  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - helper should explain missing optional parser.
        raise IngestError(
            "PyYAML is required to read knowledge manifest policy"
        ) from exc
    try:
        with path.open(encoding="utf-8-sig") as handle:
            return yaml.safe_load(handle)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        raise IngestError(str(exc)) from exc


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
            return _open_with_retry(request, limit, source).decode("utf-8")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            raise IngestError(f"failed to fetch {source}: {exc}") from exc
    return _local_text_source(Path(source), limit, source)
