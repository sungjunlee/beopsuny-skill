#!/usr/bin/env python3
"""Regression tests for the beopsuny-knowledge manifest ingestion helper."""

from __future__ import annotations

import importlib.util
import hashlib
import http.client
import io
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = ROOT / "skills/beopsuny/assets/tools/knowledge_manifest_ingest.py"
POLICY_PATH = ROOT / "skills/beopsuny/assets/policies/knowledge_manifest.yaml"
PREPARE_PATH = ROOT / "tests/forward_evals/model_era/prepare_knowledge.py"


def load_helper():
    spec = importlib.util.spec_from_file_location(
        "knowledge_manifest_ingest", HELPER_PATH
    )
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {HELPER_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_prepare_knowledge():
    spec = importlib.util.spec_from_file_location(
        "prepare_knowledge_wrapper", PREPARE_PATH
    )
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {PREPARE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class KnowledgeManifestIngestTests(unittest.TestCase):
    def write_asset(self, root: Path, relative: str, content: str) -> dict[str, object]:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {
            "id": relative.replace("/", "."),
            "version": "test",
            "url": f"file://{path}",
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "publish_ready": True,
            "url_status": "live",
        }

    def write_fixture(
        self,
        root: Path,
        *,
        content_overrides: dict[str, str] | None = None,
        manifest_overrides: dict[str, object] | None = None,
    ) -> tuple[Path, dict[str, str], dict[str, object]]:
        contents = {
            "taxonomy": "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n",
            "retrieval_hints": (
                "schema_version: 1\nasset_type: retrieval_hints\n"
                "usage_mode: expansion_after_blind_search\n"
            ),
            "authority_map.core": (
                "schema_version: 1\nasset_type: authority_map_core\n"
                "usage_mode: post_search_audit_only\n"
            ),
            "authority_map.overlay": (
                "schema_version: 1\nasset_type: authority_map_overlay\n"
                "usage_mode: post_search_audit_only\n"
            ),
            "session_schema": "schema_version: 1\n",
        }
        contents.update(content_overrides or {})
        entries = {
            "taxonomy": self.write_asset(
                root, "privacy/assets/taxonomy.yaml", contents["taxonomy"]
            ),
            "retrieval_hints": self.write_asset(
                root, "privacy/assets/retrieval-hints.yaml", contents["retrieval_hints"]
            ),
            "authority_map.core": self.write_asset(
                root,
                "privacy/assets/authority-map.core.yaml",
                contents["authority_map.core"],
            ),
            "authority_map.overlay": self.write_asset(
                root,
                "privacy/assets/authority-map.overlay.yaml",
                contents["authority_map.overlay"],
            ),
            "session_schema": self.write_asset(
                root,
                "_system/schemas/exploration-session.schema.yaml",
                contents["session_schema"],
            ),
        }
        manifest: dict[str, object] = {
            "schema_version": 1,
            "channel": "stable",
            "vertical": "privacy",
            "compatibility": {"supported_schema_versions": [1]},
            "publication": {"publish_ready": True, "url_status": "live"},
            "taxonomy": entries["taxonomy"],
            "retrieval_hints": entries["retrieval_hints"],
            "authority_map": {
                "core": entries["authority_map.core"],
                "overlay": entries["authority_map.overlay"],
            },
            "session_schema": entries["session_schema"],
        }
        manifest.update(manifest_overrides or {})
        manifest_path = root / "_system/manifests/stable.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return manifest_path, contents, manifest

    def run_channel_case(
        self,
        helper,
        root: Path,
        *,
        selected: str,
        returned: str | None,
        allow_canary: bool,
        mode: str,
        strict: bool,
    ) -> tuple[int, dict[str, object], list[str]]:
        manifest_path, _, manifest = self.write_fixture(root)
        if returned is None:
            manifest.pop("channel")
        else:
            manifest["channel"] = returned
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        policy = helper.load_yaml(POLICY_PATH)["knowledge_manifest"]
        endpoints = {row["url"] for row in policy["channels"].values()}
        original_read = helper.read_text_source
        reads: list[str] = []

        def synthetic_read(location, knowledge_root=None):
            reads.append(location)
            if location in endpoints:
                return json.dumps(manifest)
            if location != str(manifest_path) and not location.startswith("file://"):
                raise AssertionError(f"unexpected source read: {location}")
            return original_read(location, knowledge_root=knowledge_root)

        args = ["--policy", str(POLICY_PATH)]
        if selected != "stable":
            args += ["--channel", selected]
        if allow_canary:
            args.append("--allow-canary")
        if mode == "local_file":
            args += ["--manifest-file", str(manifest_path)]
        if strict:
            args.append("--strict")

        output = io.StringIO()
        with (
            patch.object(helper, "read_text_source", side_effect=synthetic_read),
            patch.object(
                helper.urllib.request,
                "urlopen",
                side_effect=AssertionError("network forbidden"),
            ),
            redirect_stdout(output),
        ):
            exit_code = helper.main(args)
        return exit_code, json.loads(output.getvalue()), reads

    def run_schema_case(
        self,
        helper,
        root: Path,
        *,
        manifest_version: int,
        advertised: list[int] | None,
        asset_version: int,
        strict: bool,
    ) -> tuple[int, dict[str, object], list[str]]:
        _, contents, _ = self.write_fixture(root)
        contents = {
            key: text.replace(
                "schema_version: 1", f"schema_version: {asset_version}"
            )
            for key, text in contents.items()
        }
        manifest_path, _, manifest = self.write_fixture(
            root,
            content_overrides=contents,
            manifest_overrides={"schema_version": manifest_version},
        )
        if advertised is None:
            manifest.pop("compatibility")
        else:
            manifest["compatibility"] = {
                "supported_schema_versions": advertised
            }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        original_read = helper.read_text_source
        reads: list[str] = []

        def tracked_read(location, knowledge_root=None):
            reads.append(location)
            return original_read(location, knowledge_root=knowledge_root)

        args = ["--manifest-file", str(manifest_path)]
        if strict:
            args.append("--strict")
        output = io.StringIO()
        with (
            patch.object(helper, "read_text_source", side_effect=tracked_read),
            patch.object(
                helper.urllib.request,
                "urlopen",
                side_effect=AssertionError("network forbidden"),
            ),
            redirect_stdout(output),
        ):
            exit_code = helper.main(args)
        return exit_code, json.loads(output.getvalue()), reads

    def test_manifest_sources_are_mutually_exclusive(self) -> None:
        helper = load_helper()
        args = ["--manifest-file", "manifest.json"]
        args += ["--manifest-url", "https://example.org/stable.json"]
        for extra in ([], ["--strict"]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    helper.parse_args(args + extra)
                self.assertEqual(error.exception.code, 2)

    def test_manifest_source_selection(self) -> None:
        helper = load_helper()
        policy = helper.load_yaml(POLICY_PATH)["knowledge_manifest"]
        default_url = policy["channels"][policy["default_channel"]]["url"]
        with tempfile.TemporaryDirectory() as tmpdir:
            path, _, _ = self.write_fixture(Path(tmpdir))
            url = "https://example.org/stable.json"
            for flags, expected in (
                (["--manifest-file", str(path)], str(path)),
                (["--manifest-url", url], url),
                ([], default_url),
            ):
                with (
                    self.subTest(flags=flags),
                    patch.object(
                        helper.urllib.request, "urlopen",
                        return_value=io.BytesIO(path.read_bytes()),
                    ),
                    patch.object(
                        helper, "read_text_source", wraps=helper.read_text_source
                    ) as read,
                ):
                    packet = helper.build_packet(helper.parse_args(flags))
                    self.assertEqual(packet["status"], "ready")
                    self.assertEqual(read.call_args_list[0].args[0], expected)

    def test_empty_manifest_source_does_not_fall_back_to_policy(self) -> None:
        helper = load_helper()
        for flag in ("--manifest-file", "--manifest-url"):
            for extra, expected in (([], 0), (["--strict"], 1)):
                output = io.StringIO()
                with self.subTest(flag=flag, extra=extra), redirect_stdout(output):
                    with patch.object(helper, "read_text_source") as read:
                        self.assertEqual(helper.main([flag, "", *extra]), expected)
                        read.assert_not_called()
                    packet = json.loads(output.getvalue())
                    self.assertEqual(packet["status"], "skipped")
                    self.assertEqual(packet["reason"], "manifest source missing")

    def test_invalid_manifest_json_fails_before_asset_reads(self) -> None:
        helper = load_helper()
        cases = [
            ('{"extra": [1e999]}', "non-finite JSON number: 1e999"),
            ('{"extra": [-1e999]}', "non-finite JSON number: -1e999"),
            ('{"extra": [NaN]}', "invalid JSON constant: NaN"),
            ('{"extra": [Infinity]}', "invalid JSON constant: Infinity"),
            ('{"extra": [-Infinity]}', "invalid JSON constant: -Infinity"),
            (
                '{"channel": null, "channel": "stable"}',
                "duplicate JSON key: 'channel'",
            ),
            (
                r'{"assets": [{"url": "a", "u\u0072l": "b"}]}',
                "duplicate JSON key: 'url'",
            ),
        ]
        args = helper.parse_args(["--manifest-file", "manifest.json"])
        for raw, reason in cases:
            with self.subTest(raw=raw), patch.object(
                helper, "read_text_source", return_value=raw
            ) as read:
                with self.assertRaises(helper.IngestError) as error:
                    helper.build_packet(args)
                self.assertEqual(str(error.exception), reason)
                read.assert_called_once_with("manifest.json", knowledge_root=None)

    def test_bom_manifest_matches_valid_packet(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            path, _, _ = self.write_fixture(
                root,
                manifest_overrides={"extra": [{"value": "NaN"}, {"value": 1.25}]},
            )
            args = helper.parse_args(["--manifest-file", str(path)])
            expected = helper.build_packet(args)
            self.assertEqual(expected["status"], "ready")
            path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
            self.assertEqual(helper.build_packet(args), expected)

            remote = helper.parse_args(
                ["--manifest-url", "https://example.org/stable.json"]
            )
            with patch.object(
                helper.urllib.request, "urlopen", return_value=io.BytesIO(path.read_bytes())
            ):
                self.assertEqual(helper.build_packet(remote), expected)

    def test_strict_json_strips_only_one_leading_bom(self) -> None:
        helper = load_helper()
        self.assertEqual(helper.loads_strict_json('\ufeff"\ufeff"'), "\ufeff")
        with self.assertRaises(ValueError):
            helper.loads_strict_json("\ufeff\ufeff{}")

    def test_duplicate_key_error_limits_repr(self) -> None:
        helper = load_helper()
        key = "x" * 200
        with self.assertRaises(ValueError) as error:
            helper.loads_strict_json(f'{{"{key}": 1, "{key}": 2}}')
        self.assertEqual(str(error.exception), "duplicate JSON key: '" + "x" * 116 + "...")

    def test_strict_asset_checksum_includes_bom(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            path, _, manifest = self.write_fixture(root)
            asset = root / "privacy/assets/taxonomy.yaml"
            original = asset.read_bytes()
            asset.write_bytes(b"\xef\xbb\xbf" + original)
            args = ["--manifest-file", str(path), "--strict"]
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(helper.main(args), 1)
            self.assertIn("taxonomy: sha256 mismatch", json.loads(output.getvalue())["reason"])

            taxonomy = manifest["taxonomy"]
            assert isinstance(taxonomy, dict)
            taxonomy["sha256"] = hashlib.sha256(asset.read_bytes()).hexdigest()
            path.write_text(json.dumps(manifest), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(helper.main(args), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "ready")

    def test_bom_yaml_policy(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            policy = Path(tmpdir) / "policy.yaml"
            policy.write_bytes(b"\xef\xbb\xbf" + POLICY_PATH.read_bytes())
            self.assertEqual(helper.load_yaml(policy), helper.load_yaml(POLICY_PATH))

    def test_json_policy_uses_strict_parser(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest, _, _ = self.write_fixture(root)
            policy = root / "policy.json"
            args = helper.parse_args(
                ["--policy", str(policy), "--manifest-file", str(manifest)]
            )
            policy.write_text(json.dumps(helper.load_yaml(POLICY_PATH)), encoding="utf-8-sig")
            self.assertEqual(helper.build_packet(args)["status"], "ready")
            policy.write_text('{"channels": {"stable": {}, "stable": {}}}', encoding="utf-8")
            with self.assertRaisesRegex(helper.IngestError, "duplicate JSON key: 'stable'"):
                helper.build_packet(args)

    def test_temp_manifest_validates_assets_and_builds_packet(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, contents, _ = self.write_fixture(root)

            packet = helper.build_packet(
                helper.parse_args(
                    [
                        "--policy",
                        str(POLICY_PATH),
                        "--manifest-file",
                        str(manifest_path),
                        "--max-asset-chars",
                        "400",
                    ]
                )
            )

        self.assertEqual(packet["status"], "ready")
        self.assertEqual(packet["channel"], "stable")
        self.assertEqual(packet["vertical"], "privacy")
        self.assertTrue(packet["injection_packet"]["not_legal_authority"])
        self.assertTrue(packet["injection_packet"]["continue_live_legal_research"])
        self.assertEqual(
            [asset["key"] for asset in packet["assets"]],
            [
                "taxonomy",
                "retrieval_hints",
                "authority_map.core",
                "authority_map.overlay",
                "session_schema",
            ],
        )
        usages = {asset["key"]: asset["usage"] for asset in packet["assets"]}
        self.assertEqual(usages["taxonomy"], "issue_framing_only")
        self.assertEqual(usages["retrieval_hints"], "expansion_after_blind_search")
        self.assertEqual(usages["authority_map.core"], "post_search_audit_only")
        self.assertEqual(usages["authority_map.overlay"], "post_search_audit_only")
        self.assertEqual(packet["delivery"]["max_asset_chars"], 400)
        self.assertEqual(packet["delivery"]["profile"], "nondefault_override")
        self.assertEqual(len(packet["delivery"]["receipt"]), 5)
        self.assertEqual(packet["injection_packet"]["rendered_sections"], contents)

    def test_consumer_schema_support_accepts_v1_with_declared_or_missing_metadata(
        self,
    ) -> None:
        helper = load_helper()
        self.assertEqual(helper.CONSUMER_SUPPORTED_SCHEMA_VERSIONS, {"1"})
        with tempfile.TemporaryDirectory() as tmpdir:
            for advertised in ([1], [], None):
                with self.subTest(advertised=advertised):
                    exit_code, packet, reads = self.run_schema_case(
                        helper,
                        Path(tmpdir),
                        manifest_version=1,
                        advertised=advertised,
                        asset_version=1,
                        strict=True,
                    )

                    self.assertEqual(exit_code, 0)
                    self.assertEqual(packet["status"], "ready")
                    self.assertIsNotNone(packet["injection_packet"])
                    self.assertEqual(
                        sum(location.startswith("file://") for location in reads), 5
                    )

    def test_producer_metadata_cannot_expand_supported_manifest_schemas(self) -> None:
        helper = load_helper()
        cases = (None, [], [999], [1, 999])
        with tempfile.TemporaryDirectory() as tmpdir:
            for advertised in cases:
                for strict, expected_exit in ((False, 0), (True, 1)):
                    with self.subTest(advertised=advertised, strict=strict):
                        exit_code, packet, reads = self.run_schema_case(
                            helper,
                            Path(tmpdir),
                            manifest_version=999,
                            advertised=advertised,
                            asset_version=999,
                            strict=strict,
                        )

                        self.assertEqual(exit_code, expected_exit)
                        self.assertEqual(packet["status"], "skipped")
                        self.assertIn(
                            "unsupported manifest schema_version=999", packet["reason"]
                        )
                        self.assertTrue(packet["continue_live_legal_research"])
                        self.assertIsNone(packet["injection_packet"])
                        self.assertEqual(packet["delivery"]["receipt"], [])
                        self.assertEqual(
                            sum(
                                location.startswith("file://") for location in reads
                            ),
                            0,
                        )

    def test_producer_metadata_cannot_expand_supported_asset_schemas(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            exit_code, packet, reads = self.run_schema_case(
                helper,
                Path(tmpdir),
                manifest_version=1,
                advertised=[1, 999],
                asset_version=999,
                strict=True,
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(packet["status"], "skipped")
        self.assertIn("unsupported asset schema_version='999'", packet["reason"])
        self.assertTrue(packet["continue_live_legal_research"])
        self.assertIsNone(packet["injection_packet"])
        self.assertEqual(
            sum(location.startswith("file://") for location in reads), 1
        )

    def test_producer_metadata_can_narrow_consumer_schema_support(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            exit_code, packet, reads = self.run_schema_case(
                helper,
                Path(tmpdir),
                manifest_version=1,
                advertised=[999],
                asset_version=1,
                strict=True,
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(packet["status"], "skipped")
        self.assertIn("unsupported manifest schema_version=1", packet["reason"])
        self.assertEqual(
            sum(location.startswith("file://") for location in reads), 0
        )

    def test_manifest_channel_matches_for_endpoint_and_local_file(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            for selected, allow_canary in (("stable", False), ("canary", True)):
                for mode in ("configured_endpoint", "local_file"):
                    with self.subTest(selected=selected, mode=mode):
                        exit_code, packet, reads = self.run_channel_case(
                            helper,
                            Path(tmpdir),
                            selected=selected,
                            returned=selected,
                            allow_canary=allow_canary,
                            mode=mode,
                            strict=True,
                        )

                        self.assertEqual(exit_code, 0)
                        self.assertEqual(packet["status"], "ready")
                        self.assertEqual(packet["channel"], selected)
                        self.assertEqual(
                            sum(location.startswith("file://") for location in reads),
                            5,
                        )

    def test_invalid_or_mismatched_manifest_channel_skips_before_assets(self) -> None:
        helper = load_helper()
        cases = [
            ("stable", "canary", False, "manifest channel mismatch"),
            ("stable", None, False, "unknown manifest channel"),
            ("stable", "unknown", False, "unknown manifest channel"),
            ("canary", "stable", True, "manifest channel mismatch"),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            for selected, returned, allow_canary, reason in cases:
                for mode in ("configured_endpoint", "local_file"):
                    with self.subTest(
                        selected=selected, returned=returned, mode=mode
                    ):
                        exit_code, packet, reads = self.run_channel_case(
                            helper,
                            Path(tmpdir),
                            selected=selected,
                            returned=returned,
                            allow_canary=allow_canary,
                            mode=mode,
                            strict=True,
                        )

                        self.assertEqual(exit_code, 1)
                        self.assertEqual(packet["status"], "skipped")
                        self.assertNotIn("channel", packet)
                        self.assertIn(reason, packet["reason"])
                        self.assertTrue(packet["continue_live_legal_research"])
                        self.assertIsNone(packet["injection_packet"])
                        self.assertEqual(packet["delivery"]["receipt"], [])
                        self.assertEqual(
                            packet["delivery"]["status"], "failed_before_delivery"
                        )
                        self.assertEqual(
                            sum(location.startswith("file://") for location in reads),
                            0,
                        )

    def test_canary_channel_still_requires_opt_in(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            for mode in ("configured_endpoint", "local_file"):
                with self.subTest(mode=mode):
                    exit_code, packet, reads = self.run_channel_case(
                        helper,
                        Path(tmpdir),
                        selected="canary",
                        returned="canary",
                        allow_canary=False,
                        mode=mode,
                        strict=True,
                    )

                    self.assertEqual(exit_code, 1)
                    self.assertEqual(packet["status"], "skipped")
                    self.assertIn("requires --allow-canary", packet["reason"])
                    self.assertEqual(reads, [])

    def test_manifest_channel_mismatch_is_fail_open_unless_strict(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            for mode in ("configured_endpoint", "local_file"):
                with self.subTest(mode=mode):
                    exit_code, packet, reads = self.run_channel_case(
                        helper,
                        Path(tmpdir),
                        selected="stable",
                        returned="canary",
                        allow_canary=False,
                        mode=mode,
                        strict=False,
                    )

                    self.assertEqual(exit_code, 0)
                    self.assertEqual(packet["status"], "skipped")
                    self.assertTrue(packet["continue_live_legal_research"])
                    self.assertIsNone(packet["injection_packet"])
                    self.assertEqual(
                        sum(location.startswith("file://") for location in reads), 0
                    )

    def test_exact_boundary_delivers_whole_section_and_one_extra_char_omits_it(
        self,
    ) -> None:
        helper = load_helper()
        taxonomy = (
            "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
            "conditions:\n  - boundary condition\n"
        )
        limit = len(taxonomy)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, _, _ = self.write_fixture(
                root, content_overrides={"taxonomy": taxonomy}
            )
            base_args = [
                "--policy",
                str(POLICY_PATH),
                "--manifest-file",
                str(manifest_path),
            ]

            ready = helper.build_packet(
                helper.parse_args([*base_args, "--max-asset-chars", str(limit)])
            )

            longer = taxonomy + "x"
            manifest_path, _, _ = self.write_fixture(
                root, content_overrides={"taxonomy": longer}
            )
            partial = helper.build_packet(
                helper.parse_args([*base_args, "--max-asset-chars", str(limit)])
            )

        self.assertEqual(ready["status"], "ready")
        self.assertEqual(
            ready["injection_packet"]["rendered_sections"]["taxonomy"], taxonomy
        )
        ready_receipt = next(
            item for item in ready["delivery"]["receipt"] if item["key"] == "taxonomy"
        )
        self.assertEqual(ready_receipt["source_chars"], limit)
        self.assertEqual(ready_receipt["delivered_chars"], limit)
        self.assertEqual(
            ready_receipt["source_sha256"], ready_receipt["delivered_sha256"]
        )
        self.assertEqual(ready_receipt["status"], "delivered")

        self.assertEqual(partial["status"], "partial")
        self.assertNotIn("taxonomy", partial["injection_packet"]["rendered_sections"])
        partial_receipt = next(
            item for item in partial["delivery"]["receipt"] if item["key"] == "taxonomy"
        )
        self.assertEqual(partial_receipt["source_chars"], limit + 1)
        self.assertEqual(partial_receipt["delivered_chars"], 0)
        self.assertIsNone(partial_receipt["delivered_sha256"])
        self.assertEqual(partial_receipt["status"], "omitted")
        self.assertEqual(partial_receipt["reason"], "source_exceeds_max_asset_chars")

    def test_long_asset_late_condition_is_never_delivered_as_a_truncated_section(
        self,
    ) -> None:
        helper = load_helper()
        long_taxonomy = (
            "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
            + "padding: "
            + ("x" * 200)
            + "\nconditions:\n  - LATE_CONDITION_MUST_REMAIN_CONNECTED\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, _, _ = self.write_fixture(
                root, content_overrides={"taxonomy": long_taxonomy}
            )
            base_args = [
                "--policy",
                str(POLICY_PATH),
                "--manifest-file",
                str(manifest_path),
            ]

            partial = helper.build_packet(
                helper.parse_args([*base_args, "--max-asset-chars", "180"])
            )
            complete = helper.build_packet(
                helper.parse_args(
                    [*base_args, "--max-asset-chars", str(len(long_taxonomy))]
                )
            )

        self.assertNotIn("taxonomy", partial["injection_packet"]["rendered_sections"])
        delivered = complete["injection_packet"]["rendered_sections"]["taxonomy"]
        self.assertIn("LATE_CONDITION_MUST_REMAIN_CONNECTED", delivered)
        self.assertEqual(delivered, long_taxonomy)

    def test_zero_budget_skips_delivery_but_keeps_full_validation_receipt_and_live_fallback(
        self,
    ) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            manifest_path, _, _ = self.write_fixture(Path(tmpdir))
            packet = helper.build_packet(
                helper.parse_args(
                    [
                        "--policy",
                        str(POLICY_PATH),
                        "--manifest-file",
                        str(manifest_path),
                        "--max-asset-chars",
                        "0",
                    ]
                )
            )

        self.assertEqual(packet["status"], "skipped")
        self.assertEqual(
            packet["reason"], "no_complete_asset_section_within_max_asset_chars"
        )
        self.assertTrue(packet["continue_live_legal_research"])
        self.assertIsNone(packet["injection_packet"])
        self.assertEqual(len(packet["assets"]), 5)
        self.assertEqual(len(packet["delivery"]["receipt"]), 5)
        self.assertTrue(
            all(item["status"] == "omitted" for item in packet["delivery"]["receipt"])
        )

    def test_oversized_assets_still_enforce_checksum_usage_and_publication(
        self,
    ) -> None:
        helper = load_helper()
        long_taxonomy = (
            "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
            + ("x" * 200)
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, _, manifest = self.write_fixture(
                root, content_overrides={"taxonomy": long_taxonomy}
            )
            retrieval = manifest["retrieval_hints"]
            assert isinstance(retrieval, dict)
            retrieval["sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(
                helper.IngestError, "retrieval_hints: sha256 mismatch"
            ):
                helper.build_packet(
                    helper.parse_args(
                        [
                            "--policy",
                            str(POLICY_PATH),
                            "--manifest-file",
                            str(manifest_path),
                            "--max-asset-chars",
                            "10",
                        ]
                    )
                )
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                exit_code = helper.main(
                    [
                        "--policy",
                        str(POLICY_PATH),
                        "--manifest-file",
                        str(manifest_path),
                        "--max-asset-chars",
                        "10",
                        "--strict",
                    ]
                )
            failed_packet = json.loads(stdout.getvalue())

        self.assertEqual(exit_code, 1)
        self.assertEqual(failed_packet["status"], "skipped")
        self.assertTrue(failed_packet["continue_live_legal_research"])
        self.assertEqual(failed_packet["delivery"]["status"], "failed_before_delivery")
        self.assertIn("retrieval_hints: sha256 mismatch", failed_packet["reason"])

        for case, content_overrides, manifest_overrides, expected_error in [
            (
                "schema",
                {
                    "taxonomy": (
                        "schema_version: 2\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
                    )
                },
                None,
                "taxonomy: unsupported asset schema_version='2'",
            ),
            (
                "usage",
                {
                    "retrieval_hints": (
                        "schema_version: 1\nasset_type: retrieval_hints\nusage_mode: issue_framing_only\n"
                    )
                },
                None,
                "retrieval_hints: usage mismatch",
            ),
            (
                "publication",
                None,
                {"publication": {"publish_ready": False, "url_status": "live"}},
                "manifest publication.publish_ready is not true",
            ),
        ]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                manifest_path, _, _ = self.write_fixture(
                    Path(tmpdir),
                    content_overrides=content_overrides,
                    manifest_overrides=manifest_overrides,
                )
                with self.assertRaisesRegex(helper.IngestError, expected_error):
                    helper.build_packet(
                        helper.parse_args(
                            [
                                "--policy",
                                str(POLICY_PATH),
                                "--manifest-file",
                                str(manifest_path),
                                "--max-asset-chars",
                                "0",
                            ]
                        )
                    )

    def test_default_limit_remains_1800(self) -> None:
        helper = load_helper()
        self.assertEqual(helper.DEFAULT_MAX_ASSET_CHARS, 1800)
        self.assertEqual(helper.parse_args([]).max_asset_chars, 1800)

    def test_evaluation_default_uses_loader_limit_and_records_missing_section(
        self,
    ) -> None:
        long_taxonomy = (
            "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
            + ("x" * 1801)
            + "\nconditions:\n  - LATE_CONDITION\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self.write_fixture(root, content_overrides={"taxonomy": long_taxonomy})
            output = root / "prepared-default"

            result = subprocess.run(
                [
                    sys.executable,
                    str(PREPARE_PATH),
                    "--knowledge-root",
                    str(root),
                    "--output",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            metadata = json.loads(
                (root / "prepared-default-metadata.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result.returncode, 1)
        self.assertFalse(output.exists())
        self.assertEqual(metadata["status"], "preparation_failed")
        self.assertEqual(metadata["packet_status"], "partial")
        self.assertEqual(metadata["delivery_profile"], "default")
        self.assertEqual(metadata["max_asset_chars"], 1800)
        self.assertIn("taxonomy", metadata["missing_staged_sections"])
        self.assertEqual(metadata["sections"]["taxonomy"]["status"], "omitted")
        self.assertIsNone(metadata["sections"]["taxonomy"]["output_sha256"])

    def test_explicit_shared_override_matches_runtime_packet_and_is_labeled_nondefault(
        self,
    ) -> None:
        helper = load_helper()
        late_taxonomy = (
            "schema_version: 1\nasset_type: taxonomy\nusage_mode: issue_framing_only\n"
            + ("x" * 2000)
            + "\nconditions:\n  - LATE_CONDITION\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, contents, _ = self.write_fixture(
                root, content_overrides={"taxonomy": late_taxonomy}
            )
            cap = max(len(content) for content in contents.values())
            runtime_packet = helper.build_packet(
                helper.parse_args(
                    [
                        "--policy",
                        str(POLICY_PATH),
                        "--manifest-file",
                        str(manifest_path),
                        "--knowledge-root",
                        str(root),
                        "--max-asset-chars",
                        str(cap),
                    ]
                )
            )
            output = root / "prepared-override"

            result = subprocess.run(
                [
                    sys.executable,
                    str(PREPARE_PATH),
                    "--knowledge-root",
                    str(root),
                    "--output",
                    str(output),
                    "--max-asset-chars",
                    str(cap),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            metadata = json.loads(
                (root / "prepared-override-metadata.json").read_text(encoding="utf-8")
            )
            staged_files = {
                "taxonomy": "taxonomy.txt",
                "retrieval_hints": "hints.txt",
                "authority_map.core": "audit-core.txt",
                "authority_map.overlay": "audit-overlay.txt",
            }
            staged_contents = {
                key: (output / filename).read_text(encoding="utf-8")
                for key, filename in staged_files.items()
            }

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runtime_packet["status"], "ready")
        self.assertEqual(metadata["status"], "prepared_not_measured")
        self.assertEqual(metadata["packet_status"], "ready")
        self.assertEqual(metadata["delivery_profile"], "nondefault_override")
        self.assertEqual(metadata["max_asset_chars"], cap)
        for key, content in staged_contents.items():
            self.assertEqual(
                content, runtime_packet["injection_packet"]["rendered_sections"][key]
            )
            section = metadata["sections"][key]
            self.assertEqual(section["status"], "delivered")
            self.assertEqual(section["source_chars"], section["delivered_chars"])
            self.assertEqual(section["source_sha256"], section["delivered_sha256"])
            self.assertEqual(section["delivered_sha256"], section["output_sha256"])
        self.assertIn("LATE_CONDITION", staged_contents["taxonomy"])

    def test_strict_rejects_complete_omission_but_default_stays_fail_open(self):
        helper = load_helper()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest, _, _ = self.write_fixture(root)
            args = ["--manifest-file", str(manifest), "--knowledge-root", str(root), "--max-asset-chars", "0"]
            for strict, expected in ((False, 0), (True, 1)):
                output = io.StringIO()
                with redirect_stdout(output):
                    result = helper.main(args + (["--strict"] if strict else []))
                self.assertEqual(result, expected)
                packet = json.loads(output.getvalue())
                self.assertEqual(packet["status"], "skipped")
                self.assertEqual(len(packet["delivery"]["receipt"]), 5)
                self.assertTrue(all(item["status"] == "omitted" for item in packet["delivery"]["receipt"]))

    def test_post_search_audit_only_usage_passes(self) -> None:
        helper = load_helper()
        content = "schema_version: 1\nasset_type: authority_map_core\nusage_mode: post_search_audit_only\n"
        result = helper.validate_asset(
            "authority_map.core",
            {"id": "x", "version": "1", "url": "file:///x", "sha256": helper.sha256_text(content), "publish_ready": True, "url_status": "live"},
            content,
            "post_search_audit_only",
            {"1"},
        )
        self.assertEqual(result["usage"], "post_search_audit_only")

    def test_legacy_audit_only_usage_fails(self) -> None:
        helper = load_helper()
        for asset_type in ("authority_map_core", "authority_map_overlay"):
            content = f"schema_version: 1\nasset_type: {asset_type}\nusage_mode: audit_only\n"
            with self.assertRaises(helper.IngestError):
                helper.validate_asset(
                    "authority_map.core" if asset_type == "authority_map_core" else "authority_map.overlay",
                    {"id": "x", "version": "1", "url": "file:///x", "sha256": helper.sha256_text(content), "publish_ready": True, "url_status": "live"},
                    content,
                    "post_search_audit_only",
                    {"1"},
                )

    def test_validate_asset_rejects_missing_fields_and_unpublished_assets(self) -> None:
        helper = load_helper()
        content = (
            "schema_version: 1\nasset_type: taxonomy\n"
            "usage_mode: issue_framing_only\n"
        )
        base = {
            "id": "x",
            "version": "1",
            "url": "file:///x",
            "sha256": helper.sha256_text(content),
            "publish_ready": True,
            "url_status": "live",
        }
        for field in ("id", "version", "url", "sha256"):
            entry = dict(base)
            entry[field] = ""
            with self.subTest(missing=field):
                with self.assertRaisesRegex(
                    helper.IngestError, f"missing {field}"
                ):
                    helper.validate_asset(
                        "taxonomy", entry, content, "issue_framing_only", {"1"}
                    )
        for label, overrides in (
            ("not publish ready", {"publish_ready": False}),
            ("stale url", {"url_status": "stale"}),
        ):
            entry = {**base, **overrides}
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    helper.IngestError, "publish-ready live"
                ):
                    helper.validate_asset(
                        "taxonomy", entry, content, "issue_framing_only", {"1"}
                    )

    def test_partial_delivery_keeps_complete_receipt_and_omits_oversized_section(
        self,
    ) -> None:
        helper = load_helper()
        long_hints = (
            "schema_version: 1\nasset_type: retrieval_hints\n"
            "usage_mode: expansion_after_blind_search\n"
            + ("x" * 250)
            + "\nOMITTED_HINT_SENTINEL\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, contents, _ = self.write_fixture(
                root, content_overrides={"retrieval_hints": long_hints}
            )
            limit = max(
                len(text)
                for key, text in contents.items()
                if key != "retrieval_hints"
            )
            self.assertGreater(len(long_hints), limit)
            packet = helper.build_packet(
                helper.parse_args(
                    [
                        "--policy",
                        str(POLICY_PATH),
                        "--manifest-file",
                        str(manifest_path),
                        "--max-asset-chars",
                        str(limit),
                    ]
                )
            )

        self.assertEqual(packet["status"], "partial")
        sections = packet["injection_packet"]["rendered_sections"]
        self.assertEqual(
            set(sections),
            {
                "taxonomy",
                "authority_map.core",
                "authority_map.overlay",
                "session_schema",
            },
        )
        self.assertNotIn("retrieval_hints", sections)
        self.assertNotIn(
            "OMITTED_HINT_SENTINEL",
            json.dumps(packet, ensure_ascii=False),
        )
        receipt = {
            item["key"]: item for item in packet["delivery"]["receipt"]
        }
        self.assertEqual(len(receipt), 5)
        omitted = receipt["retrieval_hints"]
        self.assertEqual(omitted["status"], "omitted")
        self.assertEqual(
            omitted["reason"], "source_exceeds_max_asset_chars"
        )
        self.assertEqual(omitted["source_chars"], len(long_hints))
        self.assertEqual(omitted["delivered_chars"], 0)
        self.assertIsNone(omitted["delivered_sha256"])
        for key, section in sections.items():
            with self.subTest(delivered=key):
                self.assertEqual(section, contents[key])
                self.assertEqual(receipt[key]["status"], "delivered")
                self.assertEqual(
                    receipt[key]["reason"], "within_max_asset_chars"
                )
        self.assertTrue(packet["continue_live_legal_research"])
        self.assertTrue(packet["injection_packet"]["not_legal_authority"])

    def test_strict_rejects_partial_delivery_while_default_stays_fail_open(
        self,
    ) -> None:
        helper = load_helper()
        long_hints = (
            "schema_version: 1\nasset_type: retrieval_hints\n"
            "usage_mode: expansion_after_blind_search\n"
            + ("x" * 250)
            + "\nOMITTED_HINT_SENTINEL\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            manifest_path, contents, _ = self.write_fixture(
                root, content_overrides={"retrieval_hints": long_hints}
            )
            limit = max(
                len(text)
                for key, text in contents.items()
                if key != "retrieval_hints"
            )
            self.assertGreater(len(long_hints), limit)
            base_args = [
                "--policy",
                str(POLICY_PATH),
                "--manifest-file",
                str(manifest_path),
                "--knowledge-root",
                str(root),
                "--max-asset-chars",
                str(limit),
            ]
            results: dict[bool, tuple[int, dict[str, object]]] = {}
            for strict in (False, True):
                with self.subTest(strict=strict):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        exit_code = helper.main(
                            base_args + (["--strict"] if strict else [])
                        )
                    results[strict] = (exit_code, json.loads(output.getvalue()))

        strict_exit, strict_packet = results[True]
        fail_open_exit, fail_open_packet = results[False]
        self.assertEqual(strict_exit, 1)
        self.assertEqual(fail_open_exit, 0)
        self.assertEqual(strict_packet, fail_open_packet)
        self.assertEqual(strict_packet["status"], "partial")
        self.assertIn("partial_delivery_some_assets_omitted", strict_packet["reason"])
        self.assertIn("retrieval_hints", strict_packet["reason"])
        self.assertTrue(strict_packet["continue_live_legal_research"])
        self.assertIsNotNone(strict_packet["injection_packet"])
        sections = strict_packet["injection_packet"]["rendered_sections"]
        self.assertEqual(
            set(sections),
            {
                "taxonomy",
                "authority_map.core",
                "authority_map.overlay",
                "session_schema",
            },
        )
        self.assertEqual(len(strict_packet["assets"]), 5)
        receipt = strict_packet["delivery"]["receipt"]
        self.assertEqual(len(receipt), 5)
        receipt_by_key = {item["key"]: item for item in receipt}
        self.assertEqual(set(receipt_by_key), set(contents))
        omitted = receipt_by_key["retrieval_hints"]
        self.assertEqual(omitted["status"], "omitted")
        self.assertEqual(omitted["reason"], "source_exceeds_max_asset_chars")
        self.assertEqual(omitted["source_chars"], len(long_hints))
        self.assertEqual(omitted["delivered_chars"], 0)
        self.assertIsNone(omitted["delivered_sha256"])
        for key, section in sections.items():
            with self.subTest(delivered=key):
                self.assertEqual(section, contents[key])
                row = receipt_by_key[key]
                self.assertEqual(row["status"], "delivered")
                self.assertEqual(row["reason"], "within_max_asset_chars")
                self.assertEqual(row["source_chars"], len(contents[key]))
                self.assertEqual(row["delivered_chars"], len(contents[key]))
                self.assertEqual(
                    row["source_sha256"], row["delivered_sha256"]
                )

    def test_manifest_publication_budget_and_required_assets_fail_closed(self) -> None:
        helper = load_helper()
        cases = [
            (
                "non-privacy vertical",
                {"vertical": "healthcare"},
                [],
                [],
                "only privacy vertical",
            ),
            (
                "stale publication",
                {"publication": {"publish_ready": True, "url_status": "stale"}},
                [],
                [],
                "url_status is not live",
            ),
            (
                "negative budget",
                {},
                [],
                ["--max-asset-chars", "-1"],
                "max_asset_chars must be non-negative",
            ),
            (
                "missing required asset",
                {},
                ["retrieval_hints"],
                [],
                "manifest missing required asset 'retrieval_hints'",
            ),
        ]
        for label, manifest_overrides, removals, extra_args, expected in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as tmpdir:
                manifest_path, _, manifest = self.write_fixture(
                    Path(tmpdir), manifest_overrides=manifest_overrides
                )
                for key in removals:
                    manifest.pop(key)
                if removals:
                    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                policy_path = Path(tmpdir) / "policy.yaml"
                policy_path.write_text(
                    """knowledge_manifest:
  default_channel: stable
  channels:
    stable:
      url: https://example.invalid/stable.json
  required_asset_keys:
    taxonomy:
      usage: issue_framing_only
    retrieval_hints:
      usage: expansion_after_blind_search
    authority_map.core:
      usage: post_search_audit_only
    authority_map.overlay:
      usage: post_search_audit_only
    session_schema:
      usage: validation_reference_only
""",
                    encoding="utf-8",
                )
                args = [
                    "--policy",
                    str(policy_path),
                    "--manifest-file",
                    str(manifest_path),
                    *extra_args,
                ]
                with self.assertRaisesRegex(helper.IngestError, expected):
                    helper.build_packet(helper.parse_args(args))

    def test_private_raw_failure_degrades_to_skipped_packet(self) -> None:
        helper = load_helper()
        url = "https://raw.githubusercontent.com/sungjunlee/beopsuny-knowledge/main/_system/manifests/stable.json"
        for strict, expected in ((False, 0), (True, 1)):
            error = helper.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            output = io.StringIO()
            with patch.object(helper.urllib.request, "urlopen", side_effect=error), redirect_stdout(output):
                result = helper.main(["--manifest-url", url] + (["--strict"] if strict else []))
            packet = json.loads(output.getvalue())
            self.assertEqual(result, expected)
            self.assertEqual(packet["status"], "skipped")
            self.assertTrue(packet["continue_live_legal_research"])
            self.assertIsNone(packet["injection_packet"])
            self.assertEqual(packet["delivery"]["status"], "failed_before_delivery")

    def assert_expected_skip(self, helper, args, reason="") -> None:
        for flags, expected in (([], 0), (["--strict"], 1)):
            with self.subTest(args=args, flags=flags):
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    result = helper.main(args + flags)
                self.assertEqual(result, expected)
                self.assertEqual(stderr.getvalue(), "")
                packet = json.loads(stdout.getvalue())
                self.assertEqual(packet["status"], "skipped")
                self.assertTrue(packet["continue_live_legal_research"])
                self.assertIsNone(packet["injection_packet"])
                self.assertTrue(packet["reason"])
                self.assertIn(reason, packet["reason"])

    def test_cli_rejects_invalid_manifest_sources(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "manifest.json"
            args = ["--manifest-file", str(path)]
            for data, reason in (
                (b"{", "Expecting"),
                (b"[" * 100000, "recursion"),
                (b'{"a":1,"a":2}', "duplicate JSON key"),
                (b"NaN", "invalid JSON constant"),
                (b"1e999", "non-finite JSON number"),
                (b"[]", "must be an object"),
                (b"\xff", "utf-8"),
            ):
                with self.subTest(data=data):
                    path.write_bytes(data)
                    self.assert_expected_skip(helper, args, reason)
            with patch.object(helper._io, "DEFAULT_MAX_SOURCE_BYTES", 0):
                self.assert_expected_skip(helper, args, "exceeds maximum size")
            self.assert_expected_skip(helper, ["--manifest-file", tmpdir], "regular file")

    def test_cli_rejects_missing_or_invalid_assets(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            path, _, manifest = self.write_fixture(root)
            args = ["--manifest-file", str(path)]
            asset = root / "privacy/assets/taxonomy.yaml"
            asset.write_bytes(b"\xff")
            self.assert_expected_skip(helper, args, "utf-8")
            asset.unlink()
            self.assert_expected_skip(helper, args, "taxonomy.yaml")
            manifest["taxonomy"] = {"id": "taxonomy"}
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assert_expected_skip(helper, args, "taxonomy: manifest asset missing url")

    def test_cli_rejects_bad_policy(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "policy.yaml"
            args = ["--policy", str(path), "--manifest-file", tmpdir]
            self.assert_expected_skip(helper, args, "policy.yaml")
            path.write_text("channels: [", encoding="utf-8")
            self.assert_expected_skip(helper, args, "policy.yaml")
            path.write_text("knowledge_manifest: [1]", encoding="utf-8")
            self.assert_expected_skip(helper, args, "must be an object")
            for suffix in (".json", ".yaml"):
                with self.subTest(suffix=suffix):
                    policy = path.with_suffix(suffix)
                    policy.write_bytes(b"[" * 100000)
                    self.assert_expected_skip(helper, ["--policy", str(policy)], "recursion")

    def test_cli_skips_interrupted_http_body(self) -> None:
        helper = load_helper()
        for error in (ConnectionResetError("reset"), http.client.IncompleteRead(b"x")):
            with (
                self.subTest(error=error),
                patch.object(helper.urllib.request, "urlopen") as open_url,
            ):
                response = open_url.return_value.__enter__.return_value
                response.status = 200
                response.headers = {}
                response.read.side_effect = error
                self.assert_expected_skip(
                    helper, ["--manifest-url", "https://example.org/m"], str(error)
                )

    def test_unexpected_error_returns_one_with_skipped_packet(self) -> None:
        helper = load_helper()
        for args in ([], ["--strict"]):
            with self.subTest(args=args):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.object(helper, "build_packet", side_effect=RuntimeError("boom")),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    exit_code = helper.main(args)
                self.assertEqual(exit_code, 1)
                packet = json.loads(stdout.getvalue())
                self.assertEqual(packet["status"], "skipped")
                self.assertIs(packet["continue_live_legal_research"], True)
                self.assertIsNone(packet["injection_packet"])
                self.assertIn("RuntimeError: boom", stderr.getvalue())

    def test_cli_returns_zero_for_fail_open_skip(self) -> None:
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.json"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                exit_code = helper.main(
                    ["--policy", str(POLICY_PATH), "--manifest-file", str(missing)]
                )
        self.assertEqual(exit_code, 0)
        packet = json.loads(stdout.getvalue())
        self.assertEqual(packet["status"], "skipped")
        self.assertEqual(packet["delivery"]["max_asset_chars"], 1800)
        self.assertEqual(packet["delivery"]["profile"], "default")
        self.assertEqual(packet["delivery"]["status"], "failed_before_delivery")


HELPER_SKIP_REASON = "synthetic helper did not deliver staged sections"


class PrepareKnowledgeRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_prepare_knowledge()

    def run_failed_helper(self, knowledge: Path, output: Path) -> int:
        packet = {
            "status": "skipped",
            "reason": HELPER_SKIP_REASON,
            "delivery": {"max_asset_chars": None, "receipt": []},
        }
        completed = subprocess.CompletedProcess(
            args=["knowledge-ingest"],
            returncode=1,
            stdout=json.dumps(packet),
            stderr="",
        )
        stdout = io.StringIO()
        with (
            patch.object(self.module.subprocess, "run", return_value=completed),
            redirect_stdout(stdout),
        ):
            return self.module.main(
                ["--knowledge-root", str(knowledge), "--output", str(output)]
            )

    def test_failed_retry_preserves_matching_output_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            knowledge = root / "knowledge"
            knowledge.mkdir()
            output = root / "staged"
            output.mkdir()
            staged = output / "section.txt"
            staged_bytes = b"SENTINEL_STAGED\n"
            staged.write_bytes(staged_bytes)
            digest = hashlib.sha256(staged_bytes).hexdigest()
            metadata = {
                "status": "prepared_not_measured",
                "sentinel": "SENTINEL_METADATA",
                "files": {"section.txt": digest},
            }
            meta_path = self.module.metadata_path(output)
            meta_bytes = (
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            meta_path.write_bytes(meta_bytes)
            self.assertEqual(
                json.loads(meta_bytes)["files"]["section.txt"],
                hashlib.sha256(staged.read_bytes()).hexdigest(),
            )
            before_tree = {
                path.relative_to(output).as_posix(): path.read_bytes()
                for path in output.rglob("*")
                if path.is_file()
            }

            code = self.run_failed_helper(knowledge, output)

            after_tree = {
                path.relative_to(output).as_posix(): path.read_bytes()
                for path in output.rglob("*")
                if path.is_file()
            }
            self.assertEqual(code, 1)
            self.assertEqual(after_tree, before_tree)
            self.assertEqual(meta_path.read_bytes(), meta_bytes)
            self.assertEqual(
                json.loads(meta_path.read_text(encoding="utf-8"))["status"],
                "prepared_not_measured",
            )

    def test_failed_retry_preserves_metadata_when_output_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            knowledge = root / "knowledge"
            knowledge.mkdir()
            output = root / "staged"
            meta_path = self.module.metadata_path(output)
            meta_bytes = (
                json.dumps(
                    {
                        "status": "prepared_not_measured",
                        "sentinel": "SENTINEL_METADATA_ONLY",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            meta_path.write_bytes(meta_bytes)
            self.assertFalse(output.exists())

            code = self.run_failed_helper(knowledge, output)

            self.assertEqual(code, 1)
            self.assertEqual(meta_path.read_bytes(), meta_bytes)
            self.assertFalse(output.exists())
            self.assertEqual(
                json.loads(meta_path.read_text(encoding="utf-8"))["status"],
                "prepared_not_measured",
            )

    def test_first_failure_on_new_destination_records_failure_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            knowledge = root / "knowledge"
            knowledge.mkdir()
            output = root / "staged"
            meta_path = self.module.metadata_path(output)
            self.assertFalse(output.exists())
            self.assertFalse(meta_path.exists())

            code = self.run_failed_helper(knowledge, output)

            self.assertEqual(code, 1)
            self.assertFalse(output.exists())
            metadata = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "preparation_failed")
            self.assertEqual(metadata["packet_status"], "skipped")
            self.assertEqual(metadata["failure_reason"], HELPER_SKIP_REASON)


if __name__ == "__main__":
    unittest.main()
