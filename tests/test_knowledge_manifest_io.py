"""Credential boundaries using synthetic tokens and in-memory HTTP responses."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from tests.test_knowledge_manifest_ingest import load_helper


TRUSTED_URL = "https://raw.githubusercontent.com/sungjunlee/beopsuny-knowledge/main/example.yaml"
FAKE_TOKEN = "synthetic-knowledge-token"


class MemoryHTTPHandler(urllib.request.BaseHandler):
    """Replace only the transport; urllib still performs real redirect handling."""

    handler_order = 100

    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def http_open(self, request):
        self.requests.append(request)
        status, location, body = self.replies[request.full_url]
        headers = Message()
        if location is not None:
            headers["Location"] = location
        response = urllib.response.addinfourl(
            io.BytesIO(body), headers, request.full_url, status
        )
        response.msg = "synthetic response"
        return response

    https_open = http_open


class TrackingStream(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.total_read = 0
        self.unbounded_reads = []
        self.read_sizes = []

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            self.unbounded_reads.append(size)
            raise AssertionError("unbounded read")
        self.read_sizes.append(size)
        data = super().read(size)
        self.total_read += len(data)
        return data


class BoundedMemoryHTTPHandler(urllib.request.BaseHandler):
    handler_order = 100

    def __init__(self, replies):
        self.replies = replies
        self.requests = []
        self.streams = {}

    def http_open(self, request):
        self.requests.append(request)
        status, headers_dict, body = self.replies[request.full_url]
        headers = Message()
        if isinstance(headers_dict, dict):
            header_items = headers_dict.items()
        else:
            header_items = headers_dict or []
        for key, value in header_items:
            headers[key] = value
        stream = TrackingStream(body)
        self.streams[request.full_url] = stream
        response = urllib.response.addinfourl(
            stream, headers, request.full_url, status
        )
        response.msg = "synthetic response"
        return response

    https_open = http_open


class KnowledgeManifestIOTests(unittest.TestCase):
    def setUp(self):
        self.helper = load_helper()
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def patched_transport(self, transport):
        original_build_opener = urllib.request.build_opener

        def build_opener(*handlers):
            return original_build_opener(
                urllib.request.ProxyHandler({}), transport, *handlers
            )

        return patch.object(
            urllib.request, "build_opener", side_effect=build_opener
        )

    def fetch_with_headers(self, headers, body, max_bytes=16):
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, headers, body)
        })
        with self.patched_transport(transport):
            text = self.helper.read_text_source(
                TRUSTED_URL, max_bytes=max_bytes
            )
        return text, transport.streams[TRUSTED_URL]

    def test_oversized_streaming_http_response_rejected_before_full_read(self):
        max_bytes = 16
        body = b"a" * 100
        transport = BoundedMemoryHTTPHandler({TRUSTED_URL: (200, {}, body)})
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), transport
        )
        with (
            patch.object(urllib.request, "urlopen", side_effect=opener.open),
            self.assertRaises(ValueError),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=max_bytes)
        stream = transport.streams[TRUSTED_URL]
        self.assertEqual(stream.unbounded_reads, [])
        self.assertLessEqual(stream.total_read, max_bytes + 1)
        self.assertLess(stream.total_read, len(body))

    def test_oversized_http_content_length_rejected_before_read(self):
        max_bytes = 16
        body = b"a" * 100
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {"Content-Length": str(max_bytes + 1)}, body)
        })
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), transport
        )
        with (
            patch.object(urllib.request, "urlopen", side_effect=opener.open),
            self.assertRaises(ValueError),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=max_bytes)
        stream = transport.streams[TRUSTED_URL]
        self.assertEqual(stream.total_read, 0)
        self.assertEqual(stream.unbounded_reads, [])

    def test_oversized_local_file_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(b"a" * 17)
            with self.assertRaises(ValueError):
                self.helper.read_text_source(str(path), max_bytes=16)

    def test_exact_max_bytes_accepted_for_http_and_local(self):
        max_bytes = 16
        body = b"a" * max_bytes
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {"Content-Length": str(max_bytes)}, body)
        })
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), transport
        )
        with patch.object(urllib.request, "urlopen", side_effect=opener.open):
            text = self.helper.read_text_source(
                TRUSTED_URL, max_bytes=max_bytes
            )
        self.assertEqual(text, "a" * max_bytes)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(body)
            self.assertEqual(
                self.helper.read_text_source(str(path), max_bytes=max_bytes),
                "a" * max_bytes,
            )

    def test_redirect_response_body_respects_max_bytes(self):
        max_bytes = 16
        destination = "https://unrelated.example/asset.yaml"
        redirect_body = b"r" * 100
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (302, {"Location": destination}, redirect_body),
            destination: (200, {}, b"final"),
        })
        with (
            self.patched_transport(transport),
            self.assertRaises(ValueError),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=max_bytes)
        stream = transport.streams[TRUSTED_URL]
        self.assertEqual(stream.unbounded_reads, [])
        self.assertLessEqual(stream.total_read, max_bytes + 1)
        self.assertLess(stream.total_read, len(redirect_body))

    def test_redirect_chain_bounds_each_hop_response_body(self):
        max_bytes = 16
        middle = "https://unrelated.example/redirect"
        final = "https://unrelated.example/final.yaml"
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (302, {"Location": middle}, b""),
            middle: (307, {"Location": final}, b"m" * 100),
            final: (200, {}, b"final"),
        })
        with (
            self.patched_transport(transport),
            self.assertRaises(ValueError),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=max_bytes)
        for url in (TRUSTED_URL, middle):
            stream = transport.streams[url]
            self.assertEqual(stream.unbounded_reads, [])
            self.assertLessEqual(stream.total_read, max_bytes + 1)
        self.assertNotIn(final, transport.streams)

    def test_redirect_response_body_within_cap_is_followed(self):
        destination = "https://unrelated.example/asset.yaml"
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (302, {"Location": destination}, b"small"),
            destination: (200, {}, b"final body"),
        })
        with self.patched_transport(transport):
            text = self.helper.read_text_source(TRUSTED_URL, max_bytes=16)
        self.assertEqual(text, "final body")

    def test_redirect_premature_eof_with_content_length_rejected(self):
        destination = "https://unrelated.example/asset.yaml"
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (
                302,
                {"Location": destination, "Content-Length": "10"},
                b"short",
            ),
            destination: (200, {}, b"final"),
        })
        with (
            self.patched_transport(transport),
            self.assertRaisesRegex(ValueError, "incomplete response body"),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=16)
        self.assertNotIn(destination, transport.streams)
        self.assertTrue(transport.streams[TRUSTED_URL].closed)

    def test_redirect_content_length_headers_validated(self):
        destination = "https://unrelated.example/asset.yaml"
        cases = (
            ([("Content-Length", "100")], b"", "maximum size"),
            ([("Content-Length", "5x")], b"hello", "invalid Content-Length"),
            (
                [("Content-Length", "5"), ("Content-Length", "6")],
                b"hello",
                "conflicting Content-Length",
            ),
        )
        for extra, body, message in cases:
            with self.subTest(headers=extra):
                headers = [("Location", destination), *extra]
                transport = BoundedMemoryHTTPHandler({
                    TRUSTED_URL: (302, headers, body),
                    destination: (200, {}, b"final"),
                })
                with (
                    self.patched_transport(transport),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    self.helper.read_text_source(TRUSTED_URL, max_bytes=16)
                self.assertNotIn(destination, transport.streams)
                self.assertEqual(transport.streams[TRUSTED_URL].total_read, 0)

    def test_redirect_with_matching_or_chunked_length_is_followed(self):
        destination = "https://unrelated.example/asset.yaml"
        for extra, body in (
            ({"Content-Length": "5"}, b"small"),
            ({"Content-Length": "5, 5"}, b"small"),
            ({"Content-Length": "10", "Transfer-Encoding": "chunked"}, b"small"),
        ):
            with self.subTest(headers=extra):
                transport = BoundedMemoryHTTPHandler({
                    TRUSTED_URL: (302, {"Location": destination, **extra}, body),
                    destination: (200, {}, b"final body"),
                })
                with self.patched_transport(transport):
                    text = self.helper.read_text_source(
                        TRUSTED_URL, max_bytes=16
                    )
                self.assertEqual(text, "final body")

    def test_bounded_redirect_handler_still_drops_token(self):
        os.environ["BEOPSUNY_KNOWLEDGE_TOKEN"] = FAKE_TOKEN
        destination = "https://unrelated.example/asset.yaml"
        transport = MemoryHTTPHandler({
            TRUSTED_URL: (302, destination, b""),
            destination: (200, None, b"synthetic body"),
        })
        with self.patched_transport(transport):
            text = self.helper.read_text_source(TRUSTED_URL)
        self.assertEqual(text, "synthetic body")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(
            transport.requests[0].get_header("Authorization"),
            f"Bearer {FAKE_TOKEN}",
        )
        self.assertIsNone(transport.requests[1].get_header("Authorization"))

    def test_premature_eof_with_content_length_rejected(self):
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {"Content-Length": "10"}, b"short")
        })
        with (
            self.patched_transport(transport),
            self.assertRaisesRegex(ValueError, "incomplete response body"),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=16)

    def test_chunked_response_does_not_require_content_length_match(self):
        text, _ = self.fetch_with_headers(
            {"Content-Length": "10", "Transfer-Encoding": "chunked"},
            b"short",
        )
        self.assertEqual(text, "short")

    def test_duplicate_equivalent_content_length_accepted(self):
        for headers in (
            [("Content-Length", "5"), ("Content-Length", "5")],
            {"Content-Length": "5, 5"},
        ):
            with self.subTest(headers=headers):
                text, _ = self.fetch_with_headers(headers, b"hello")
                self.assertEqual(text, "hello")

    def test_conflicting_content_length_rejected(self):
        for headers in (
            [("Content-Length", "5"), ("Content-Length", "6")],
            {"Content-Length": "5, 6"},
        ):
            with self.subTest(headers=headers):
                with self.assertRaisesRegex(ValueError, "conflicting Content-Length"):
                    self.fetch_with_headers(headers, b"hello")

    def test_duplicate_oversized_content_length_rejected(self):
        for headers in (
            [("Content-Length", "100"), ("Content-Length", "100")],
            {"Content-Length": "100, 100"},
        ):
            with self.subTest(headers=headers):
                with self.assertRaisesRegex(ValueError, "maximum size"):
                    self.fetch_with_headers(headers, b"a" * 100)

    def test_malformed_content_length_rejected(self):
        for value in ("not-a-number", "", "5,", "5x", "-1", "1.5", "  "):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "invalid Content-Length"):
                    self.fetch_with_headers({"Content-Length": value}, b"hello")

    def test_zero_and_negative_max_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.yaml"
            empty.write_bytes(b"")
            nonempty = Path(directory) / "nonempty.yaml"
            nonempty.write_bytes(b"x")
            self.assertEqual(
                self.helper.read_text_source(str(empty), max_bytes=0), ""
            )
            with self.assertRaisesRegex(ValueError, "maximum size"):
                self.helper.read_text_source(str(nonempty), max_bytes=0)
            with self.assertRaisesRegex(ValueError, "non-negative"):
                self.helper.read_text_source(str(nonempty), max_bytes=-1)
        text, _ = self.fetch_with_headers({"Content-Length": "0"}, b"", max_bytes=0)
        self.assertEqual(text, "")
        with self.assertRaisesRegex(ValueError, "maximum size"):
            self.fetch_with_headers({}, b"x", max_bytes=0)

    def test_non_regular_file_rejected_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo unavailable")
        with tempfile.TemporaryDirectory() as directory:
            fifo = Path(directory) / "source.pipe"
            os.mkfifo(fifo)
            for source in (str(fifo), f"file://{fifo}"):
                with self.subTest(source=source):
                    with self.assertRaisesRegex(
                        ValueError, "not a regular file"
                    ):
                        self.helper.read_text_source(source, max_bytes=16)

    def test_local_text_normalizes_universal_newlines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(b"line1\r\nline2\rline3\n")
            for source in (str(path), f"file://{path}"):
                with self.subTest(source=source):
                    self.assertEqual(
                        self.helper.read_text_source(source),
                        "line1\nline2\nline3\n",
                    )
            path.write_bytes(b"a\r\nb")
            self.assertEqual(
                self.helper.read_text_source(str(path), max_bytes=4), "a\nb"
            )
            with self.assertRaisesRegex(ValueError, "maximum size"):
                self.helper.read_text_source(str(path), max_bytes=3)

    def test_local_knowledge_source_normalizes_universal_newlines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "example.yaml"
            local.write_bytes(b"a\r\nb\rc")
            self.assertEqual(
                self.helper.read_text_source(TRUSTED_URL, knowledge_root=root),
                "a\nb\nc",
            )

    def test_bom_is_preserved_and_counts_toward_limit(self):
        text = "한\r\n글\r\ufeff"
        body = text.encode("utf-8-sig")
        limit = len(body)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(body)
            self.assertEqual(
                self.helper.read_text_source(str(path), max_bytes=limit),
                "\ufeff한\n글\n\ufeff",
            )
            with self.assertRaisesRegex(ValueError, "maximum size"):
                self.helper.read_text_source(str(path), max_bytes=limit - 1)
        remote, _ = self.fetch_with_headers({}, body, max_bytes=limit)
        self.assertEqual(remote, "\ufeff" + text)
        with self.assertRaisesRegex(ValueError, "maximum size"):
            self.fetch_with_headers({}, body, max_bytes=limit - 1)

    def test_invalid_utf8_after_bom_rejected(self):
        body = b"\xef\xbb\xbf\xff"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(body)
            with self.assertRaises(UnicodeDecodeError):
                self.helper.read_text_source(str(path))
        with self.assertRaises(UnicodeDecodeError):
            self.fetch_with_headers({}, body)

    def test_invalid_utf8_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.yaml"
            path.write_bytes(b"\xff\xfe")
            with self.assertRaises(UnicodeDecodeError):
                self.helper.read_text_source(str(path))
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {}, b"\xff\xfe")
        })
        with (
            self.patched_transport(transport),
            self.assertRaises(UnicodeDecodeError),
        ):
            self.helper.read_text_source(TRUSTED_URL, max_bytes=16)

    def test_multi_chunk_reads_accepted_and_bounded(self):
        chunk_size = self.helper._io._READ_CHUNK_BYTES
        body = b"a" * (chunk_size * 2 + 37)
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {}, body)
        })
        with self.patched_transport(transport):
            text = self.helper.read_text_source(
                TRUSTED_URL, max_bytes=len(body)
            )
        self.assertEqual(text, body.decode("utf-8"))
        stream = transport.streams[TRUSTED_URL]
        self.assertEqual(stream.total_read, len(body))
        self.assertGreaterEqual(len(stream.read_sizes), 3)
        self.assertEqual(stream.unbounded_reads, [])
        oversized = body + b"x"
        max_bytes = chunk_size + 10
        transport = BoundedMemoryHTTPHandler({
            TRUSTED_URL: (200, {}, oversized)
        })
        with (
            self.patched_transport(transport),
            self.assertRaisesRegex(ValueError, "maximum size"),
        ):
            self.helper.read_text_source(
                TRUSTED_URL, max_bytes=max_bytes
            )
        stream = transport.streams[TRUSTED_URL]
        self.assertEqual(stream.unbounded_reads, [])
        self.assertEqual(stream.total_read, max_bytes + 1)
        self.assertLess(stream.total_read, len(oversized))
        self.assertGreaterEqual(len(stream.read_sizes), 2)

    def read_requests(self, source, replies):
        transport = MemoryHTTPHandler(replies)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), transport
        )
        # An unexpected URL must fail the test, never fall back to the network.
        with patch.object(urllib.request, "urlopen", side_effect=opener.open):
            text = self.helper.read_text_source(source)
        self.assertEqual(text, "synthetic body")
        return transport.requests

    def test_trusted_https_origin_receives_preferred_token(self):
        os.environ.update(
            BEOPSUNY_KNOWLEDGE_TOKEN=FAKE_TOKEN, GITHUB_TOKEN="synthetic-fallback"
        )
        for source in (
            TRUSTED_URL,
            TRUSTED_URL.replace(".com/", ".com:443/"),
            TRUSTED_URL.replace("raw.githubusercontent.com", "RAW.GITHUBUSERCONTENT.COM"),
        ):
            with self.subTest(source=source):
                requests = self.read_requests(
                    source, {source: (200, None, b"synthetic body")}
                )
                self.assertEqual(requests[0].get_header("Authorization"), f"Bearer {FAKE_TOKEN}")
                self.assertEqual(requests[0].get_header("User-agent"), "beopsuny-knowledge-ingest")

    def test_github_token_fallback_and_anonymous_fetch(self):
        for environment, expected in (
            ({"GITHUB_TOKEN": "synthetic-fallback"}, "Bearer synthetic-fallback"),
            (
                {"BEOPSUNY_KNOWLEDGE_TOKEN": "", "GITHUB_TOKEN": "synthetic-fallback"},
                "Bearer synthetic-fallback",
            ),
            ({}, None),
        ):
            with (
                self.subTest(environment=environment),
                patch.dict(os.environ, environment, clear=True),
            ):
                requests = self.read_requests(
                    TRUSTED_URL, {TRUSTED_URL: (200, None, b"synthetic body")}
                )
                self.assertEqual(requests[0].get_header("Authorization"), expected)

    def test_other_origins_ports_and_userinfo_never_receive_token(self):
        for variable in ("BEOPSUNY_KNOWLEDGE_TOKEN", "GITHUB_TOKEN"):
            with patch.dict(os.environ, {variable: FAKE_TOKEN}, clear=True):
                for source in (
                    "http://raw.githubusercontent.com/example.yaml",
                    "http://unrelated.example/example.yaml",
                    "https://unrelated.example/example.yaml",
                    "https://api.github.com/example.yaml",
                    "https://raw.githubusercontent.com.evil.example/example.yaml",
                    "https://raw.githubusercontent.com./example.yaml",
                    "https://raw.githubusercontent.com:444/example.yaml",
                    "https://raw.githubusercontent.com:0/example.yaml",
                    "https://raw.githubusercontent.com@evil.example/example.yaml",
                    "https://user@raw.githubusercontent.com/example.yaml",
                    "https://user:password@raw.githubusercontent.com/example.yaml",
                    "https://@raw.githubusercontent.com/example.yaml",
                ):
                    with self.subTest(variable=variable, source=source):
                        requests = self.read_requests(
                            source, {source: (200, None, b"synthetic body")}
                        )
                        self.assertIsNone(requests[0].get_header("Authorization"))

    def test_malformed_ports_never_receive_token(self):
        os.environ["BEOPSUNY_KNOWLEDGE_TOKEN"] = FAKE_TOKEN
        for port in ("invalid", "65536", "-1"):
            source = f"https://raw.githubusercontent.com:{port}/example.yaml"
            with self.subTest(port=port):
                requests = self.read_requests(
                    source, {source: (200, None, b"synthetic body")}
                )
                self.assertIsNone(requests[0].get_header("Authorization"))

    def test_redirects_drop_token_including_same_origin_and_downgrade(self):
        os.environ["BEOPSUNY_KNOWLEDGE_TOKEN"] = FAKE_TOKEN
        for status in (301, 302, 303, 307, 308):
            for location in (
                "https://unrelated.example/asset.yaml",
                "http://raw.githubusercontent.com/asset.yaml",
                "https://raw.githubusercontent.com:444/asset.yaml",
                "https://raw.githubusercontent.com/asset.yaml",
                "/asset.yaml",
                "//unrelated.example/asset.yaml",
            ):
                destination = urllib.parse.urljoin(TRUSTED_URL, location)
                with self.subTest(status=status, location=location):
                    requests = self.read_requests(TRUSTED_URL, {
                        TRUSTED_URL: (status, location, b""),
                        destination: (200, None, b"synthetic body"),
                    })
                    self.assertEqual(len(requests), 2)
                    self.assertEqual(
                        requests[0].get_header("Authorization"), f"Bearer {FAKE_TOKEN}"
                    )
                    self.assertIsNone(requests[1].get_header("Authorization"))

    def test_redirect_chain_does_not_restore_token_on_return_to_trusted_origin(self):
        os.environ["GITHUB_TOKEN"] = FAKE_TOKEN
        middle = "https://unrelated.example/redirect"
        final = "https://raw.githubusercontent.com/final.yaml"
        requests = self.read_requests(TRUSTED_URL, {
            TRUSTED_URL: (302, middle, b""),
            middle: (307, final, b""),
            final: (200, None, b"synthetic body"),
        })
        self.assertEqual(len(requests), 3)
        self.assertIsNone(requests[1].get_header("Authorization"))
        self.assertIsNone(requests[2].get_header("Authorization"))

    def test_anonymous_redirect_to_trusted_origin_stays_anonymous(self):
        os.environ["GITHUB_TOKEN"] = FAKE_TOKEN
        source = "https://unrelated.example/redirect"
        requests = self.read_requests(source, {
            source: (302, TRUSTED_URL, b""),
            TRUSTED_URL: (200, None, b"synthetic body"),
        })
        self.assertTrue(all(request.get_header("Authorization") is None for request in requests))

    def test_knowledge_root_rewrites_only_trusted_main_raw_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "example.yaml"
            local.write_text("synthetic local body", encoding="utf-8")
            self.assertEqual(
                "synthetic local body",
                self.helper.read_text_source(TRUSTED_URL, knowledge_root=root),
            )
            other = (
                "https://raw.githubusercontent.com/sungjunlee/other-repo/main/"
                "asset.yaml"
            )
            transport = MemoryHTTPHandler(
                {other: (200, None, b"synthetic remote body")}
            )
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), transport
            )
            with patch.object(
                urllib.request, "urlopen", side_effect=opener.open
            ):
                text = self.helper.read_text_source(other, knowledge_root=root)
            self.assertEqual(text, "synthetic remote body")
            self.assertEqual(len(transport.requests), 1)

    def test_knowledge_root_valid_nested_relative_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "privacy/assets/taxonomy.yaml"
            nested.parent.mkdir(parents=True)
            nested.write_text("synthetic nested body", encoding="utf-8")
            source = (
                "https://raw.githubusercontent.com/sungjunlee/beopsuny-knowledge/"
                "main/privacy/assets/taxonomy.yaml"
            )
            self.assertEqual(
                "synthetic nested body",
                self.helper.read_text_source(source, knowledge_root=root),
            )

    def test_knowledge_root_rejects_traversal_and_encoded_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            (base / "outside.yaml").write_text("secret", encoding="utf-8")
            trusted_prefix = (
                "https://raw.githubusercontent.com/sungjunlee/beopsuny-knowledge/"
                "main/"
            )
            cases = {
                "dotdot": "../outside.yaml",
                "percent_encoded_dotdot": "%2e%2e/outside.yaml",
                "absolute_suffix": "/etc/passwd",
                "encoded_absolute_suffix": "%2Fetc%2Fpasswd",
                "backslash_traversal": "..\\outside.yaml",
                "encoded_backslash_traversal": "..%5Coutside.yaml",
                "nul_byte": "example.yaml%00.txt",
            }
            for label, relative in cases.items():
                with self.subTest(label=label):
                    with self.assertRaises(self.helper.IngestError):
                        self.helper.read_text_source(
                            trusted_prefix + relative, knowledge_root=root
                        )

    def test_knowledge_root_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            outside = base / "outside.yaml"
            outside.write_text("secret", encoding="utf-8")
            (root / "linked.yaml").symlink_to(outside)
            source = (
                "https://raw.githubusercontent.com/sungjunlee/beopsuny-knowledge/"
                "main/linked.yaml"
            )
            with self.assertRaises(self.helper.IngestError):
                self.helper.read_text_source(source, knowledge_root=root)

    def test_rate_limit_retries_once_and_honors_retry_after(self):
        for value, expected in (
            ("2", 2),
            ("Thu, 01 Jan 1970 00:00:04 GMT", 3),
            ("9999", 5),
            ("invalid", 0.25),
        ):
            with self.subTest(value=value):
                error = urllib.error.HTTPError(
                    TRUSTED_URL, 429, "Busy", {"Retry-After": value}, io.BytesIO()
                )
                with (
                    patch.object(urllib.request, "urlopen", side_effect=[error, io.BytesIO(b"ok")]) as opener,
                    patch("time.time", return_value=1),
                    patch("random.uniform", return_value=0),
                    patch("time.sleep") as sleep,
                    self.assertLogs("knowledge_manifest_io", level="WARNING") as logs,
                ):
                    self.assertEqual(self.helper.read_text_source(TRUSTED_URL), "ok")
                self.assertEqual(opener.call_count, 2)
                sleep.assert_called_once_with(expected)
                self.assertEqual(len(logs.records), 1)
                self.assertIn("retry 1/2", logs.output[0])

    def test_timeout_retries_with_exponential_backoff(self):
        with (
            patch.object(urllib.request, "urlopen", side_effect=[
                TimeoutError(), urllib.error.URLError(TimeoutError()), io.BytesIO(b"ok")
            ]),
            patch("random.uniform", return_value=0.05),
            patch("time.sleep") as sleep,
            self.assertLogs("knowledge_manifest_io", level="WARNING"),
        ):
            self.assertEqual(self.helper.read_text_source(TRUSTED_URL), "ok")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.3, 0.55])

    def test_service_unavailable_exhausts_retries_and_skips(self):
        for strict, expected_exit in ((False, 0), (True, 1)):
            with self.subTest(strict=strict):
                transport = MemoryHTTPHandler({TRUSTED_URL: (503, None, b"")})
                output = io.StringIO()
                args = ["--manifest-url", TRUSTED_URL] + (["--strict"] if strict else [])
                with (
                    self.patched_transport(transport),
                    patch("time.sleep") as sleep,
                    self.assertLogs("knowledge_manifest_io", level="WARNING") as logs,
                    redirect_stdout(output),
                ):
                    result = self.helper.main(args)
                self.assertEqual(len(transport.requests), 3)
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(len(logs.records), 2)
                self.assertEqual(result, expected_exit)
                packet = json.loads(output.getvalue())
                self.assertEqual(packet["status"], "skipped")
                self.assertTrue(packet["continue_live_legal_research"])
                self.assertIsNone(packet["injection_packet"])

    def test_redirect_auth_failure_keeps_skip_and_strict_exit_behavior(self):
        os.environ["BEOPSUNY_KNOWLEDGE_TOKEN"] = FAKE_TOKEN
        destination = "https://unrelated.example/private.yaml"
        for strict, expected_exit in ((False, 0), (True, 1)):
            with self.subTest(strict=strict):
                transport = MemoryHTTPHandler({
                    TRUSTED_URL: (302, destination, b""),
                    destination: (401, None, b""),
                })
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), transport)
                output = io.StringIO()
                args = ["--manifest-url", TRUSTED_URL] + (["--strict"] if strict else [])
                with (
                    patch.object(urllib.request, "urlopen", side_effect=opener.open),
                    redirect_stdout(output),
                ):
                    result = self.helper.main(args)
                packet = json.loads(output.getvalue())
                self.assertEqual(result, expected_exit)
                self.assertEqual(packet["status"], "skipped")
                self.assertTrue(packet["continue_live_legal_research"])
                self.assertIsNone(packet["injection_packet"])
                self.assertNotIn(FAKE_TOKEN, output.getvalue())
                self.assertIsNone(transport.requests[-1].get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
