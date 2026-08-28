#!/usr/bin/env python3
"""Maintain user-requested extraction fields for mineru-contract-extractor."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


DEFAULT_CONFIG = Path(__file__).parents[1] / "references" / "field_config.json"
VALID_SCOPES = {"contract", "distributor"}


def load_config(path: Path = DEFAULT_CONFIG) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def save_config(config: dict[str, Any], path: Path = DEFAULT_CONFIG) -> None:
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def add_field(
    config: dict[str, Any], name: str, aliases: list[str], scope: str = "contract", required: bool = True
) -> dict[str, Any]:
    if scope not in VALID_SCOPES:
        raise ValueError(f"scope must be one of: {', '.join(sorted(VALID_SCOPES))}")
    clean_name = name.strip()
    clean_aliases = _dedupe([clean_name, *aliases])
    if not clean_name or not clean_aliases:
        raise ValueError("name and at least one alias are required")
    bucket = config.setdefault(scope, {})
    existing = bucket.get(clean_name, {})
    bucket[clean_name] = {
        "display_name": existing.get("display_name", clean_name),
        "aliases": _dedupe([*existing.get("aliases", []), *clean_aliases]),
        "required": required if "required" not in existing else bool(existing["required"] or required),
    }
    return config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Add or list MinerU contract extraction fields")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    subparsers = parser.add_subparsers(dest="command", required=True)
    add = subparsers.add_parser("add", help="Add or merge a field")
    add.add_argument("--name", required=True)
    add.add_argument("--aliases", required=True, help="Comma-separated labels expected in OCR text")
    add.add_argument("--scope", choices=sorted(VALID_SCOPES), default="contract")
    add.add_argument("--optional", action="store_true", help="Do not require this field for review pass")
    subparsers.add_parser("list", help="Print the configured fields")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config(args.config)
    if args.command == "list":
        print(json.dumps(config, ensure_ascii=False, indent=2))
        return 0
    aliases = [value.strip() for value in args.aliases.split(",") if value.strip()]
    add_field(config, args.name, aliases, args.scope, not args.optional)
    save_config(config, args.config)
    print(json.dumps(config[args.scope][args.name.strip()], ensure_ascii=False, indent=2))
    return 0


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


if __name__ == "__main__":
    raise SystemExit(main())
