#!/usr/bin/env python3
"""Fetch and validate beopsuny-knowledge manifest assets.

Expected input, network, auth, schema, checksum, and usage-mode failures
return a skipped packet. Partial asset delivery returns a partial packet.
Both exit 0 by default and 1 with ``--strict``. Unexpected errors always
exit 1 with a skipped packet and a diagnostic on stderr. The caller must
continue live legal research in all cases.
"""

from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import sys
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
_io = _load_sibling("knowledge_manifest_io")
IngestError = _validate.IngestError
sha256_text = _validate.sha256_text
yaml_header = _validate.yaml_header
manifest_asset_entries = _validate.manifest_asset_entries
validate_publication = _validate.validate_publication
validate_asset = _validate.validate_asset
loads_strict_json = _io.loads_strict_json
load_yaml = _io.load_yaml
read_text_source = _io.read_text_source
RAW_MAIN_MARKER = _io.RAW_MAIN_MARKER
urllib = _io.urllib

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_POLICY = ROOT / "skills/beopsuny/assets/policies/knowledge_manifest.yaml"
DEFAULT_MAX_ASSET_CHARS = 1800
CONSUMER_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1"})


def delivery_profile(max_asset_chars: int | None) -> str:
    if max_asset_chars is None:
        return "unknown"
    if max_asset_chars == DEFAULT_MAX_ASSET_CHARS:
        return "default"
    return "nondefault_override"


def _read_source(source: str, knowledge_root: Path | None = None) -> str:
    try:
        return read_text_source(source, knowledge_root=knowledge_root)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise IngestError(str(exc)) from exc


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise IngestError(f"{name} must be an object")
    return value


def _read_json_object(source: str, knowledge_root: Path | None = None) -> dict[str, Any]:
    text = _read_source(source, knowledge_root)
    try:
        return _mapping(loads_strict_json(text), source)
    except (ValueError, RecursionError) as exc:
        raise IngestError(str(exc)) from exc


def build_packet(args: argparse.Namespace) -> dict[str, Any]:
    policy_path = Path(args.policy)
    if policy_path.suffix.lower() == ".json":
        policy = _read_json_object(str(policy_path))
    else:
        policy = _mapping(load_yaml(policy_path), "policy")
    manifest_policy = _mapping(policy.get("knowledge_manifest", {}), "knowledge_manifest")
    channel = args.channel or manifest_policy.get("default_channel", "stable")
    if not isinstance(channel, str):
        raise IngestError("manifest channel must be a string")
    channels = _mapping(manifest_policy.get("channels", {}), "channels")
    channel_policy = channels.get(channel)
    if not isinstance(channel_policy, dict):
        raise IngestError(f"unknown manifest channel {channel!r}")
    if channel == "canary" and not args.allow_canary:
        raise IngestError("canary channel requires --allow-canary")

    if args.manifest_file is not None:
        manifest_source = args.manifest_file
    elif args.manifest_url is not None:
        manifest_source = args.manifest_url
    else:
        manifest_source = channel_policy.get("url")
    if not manifest_source:
        raise IngestError("manifest source missing")
    knowledge_root = (
        Path(args.knowledge_root).resolve() if args.knowledge_root else None
    )
    manifest = _read_json_object(str(manifest_source), knowledge_root)
    manifest_channel = manifest.get("channel")
    if not isinstance(manifest_channel, str) or manifest_channel not in channels:
        raise IngestError(f"unknown manifest channel {manifest_channel!r}")
    if manifest_channel != channel:
        raise IngestError(
            f"manifest channel mismatch expected={channel!r} actual={manifest_channel!r}"
        )
    compatibility = _mapping(manifest.get("compatibility", {}), "compatibility")
    versions = compatibility.get("supported_schema_versions", [])
    if not isinstance(versions, list):
        raise IngestError("supported_schema_versions must be a list")
    advertised = {str(item) for item in versions}
    supported = set(CONSUMER_SUPPORTED_SCHEMA_VERSIONS)
    if advertised:
        supported.intersection_update(advertised)
    for field in ("publication", "authority_map"):
        _mapping(manifest.get(field, {}), field)
    validate_publication(manifest, supported)

    expected_assets = _mapping(
        manifest_policy.get("required_asset_keys", {}), "required_asset_keys"
    )
    entries = manifest_asset_entries(manifest)
    max_chars = int(args.max_asset_chars)
    if max_chars < 0:
        raise IngestError("max_asset_chars must be non-negative")
    assets: list[dict[str, Any]] = []
    rendered_sections: dict[str, str] = {}
    delivery_receipt: list[dict[str, Any]] = []
    for key, expected in expected_assets.items():
        entry = entries.get(key)
        if not isinstance(entry, dict) or not entry:
            raise IngestError(f"manifest missing required asset {key!r}")
        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            raise IngestError(f"{key}: manifest asset missing url")
        expected_usage = str(_mapping(expected, key).get("usage", ""))
        content = _read_source(url, knowledge_root)
        asset = validate_asset(key, entry, content, expected_usage, supported)
        assets.append(asset)
        if len(content) <= max_chars:
            rendered_sections[key] = content
            delivery_receipt.append(
                {
                    "key": key,
                    "source_chars": len(content),
                    "source_sha256": asset["sha256"],
                    "delivered_chars": len(content),
                    "delivered_sha256": asset["sha256"],
                    "status": "delivered",
                    "reason": "within_max_asset_chars",
                }
            )
        else:
            delivery_receipt.append(
                {
                    "key": key,
                    "source_chars": len(content),
                    "source_sha256": asset["sha256"],
                    "delivered_chars": 0,
                    "delivered_sha256": None,
                    "status": "omitted",
                    "reason": "source_exceeds_max_asset_chars",
                }
            )

    delivered_count = len(rendered_sections)
    if delivered_count == len(expected_assets):
        status = "ready"
    elif delivered_count:
        status = "partial"
    else:
        status = "skipped"

    packet: dict[str, Any] = {
        "status": status,
        "channel": channel,
        "vertical": "privacy",
        "manifest_schema_version": str(manifest.get("schema_version")),
        "assets": assets,
        "delivery": {
            "max_asset_chars": max_chars,
            "profile": delivery_profile(max_chars),
            "receipt": delivery_receipt,
        },
        "continue_live_legal_research": True,
    }
    if rendered_sections:
        packet["injection_packet"] = {
            "use": "post_blind_recall_and_audit_only",
            "not_legal_authority": True,
            "continue_live_legal_research": True,
            "rendered_sections": rendered_sections,
        }
        if status == "partial":
            omitted_keys = [
                key for key in expected_assets if key not in rendered_sections
            ]
            packet["reason"] = (
                "partial_delivery_some_assets_omitted: " + ", ".join(omitted_keys)
            )
    else:
        packet["reason"] = "no_complete_asset_section_within_max_asset_chars"
        packet["injection_packet"] = None
    return packet


def skipped_packet(reason: str, max_asset_chars: int | None = None) -> dict[str, Any]:
    return {
        "status": "skipped",
        "reason": reason,
        "continue_live_legal_research": True,
        "delivery": {
            "max_asset_chars": max_asset_chars,
            "profile": delivery_profile(max_asset_chars),
            "receipt": [],
            "status": "failed_before_delivery",
            "reason": reason,
        },
        "injection_packet": None,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", default=str(DEFAULT_POLICY))
    parser.add_argument("--channel", default=None)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--manifest-url")
    source.add_argument("--manifest-file")
    parser.add_argument("--knowledge-root", default=None)
    parser.add_argument("--allow-canary", action="store_true")
    parser.add_argument("--max-asset-chars", type=int, default=DEFAULT_MAX_ASSET_CHARS)
    parser.add_argument("--strict", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        packet = build_packet(args)
        exit_code = (
            1
            if args.strict and packet["status"] in {"skipped", "partial"}
            else 0
        )
    except IngestError as exc:
        packet = skipped_packet(str(exc), max_asset_chars=args.max_asset_chars)
        exit_code = 1 if args.strict else 0
    except Exception as exc:  # noqa: BLE001 - preserve the packet on unexpected failures.
        packet = skipped_packet(str(exc), max_asset_chars=args.max_asset_chars)
        print(f"Unexpected ingest error: {type(exc).__name__}: {exc}", file=sys.stderr)
        exit_code = 1
    print(json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
