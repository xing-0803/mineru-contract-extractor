#!/usr/bin/env python3
"""Keep only BOQ rows that agree across independent extraction results."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path


def key(item: dict) -> tuple[str, str, str, str]:
    def normalize(value):
        return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(value or "")).lower()
    return tuple(normalize(item.get(name)) for name in ("product_name", "product_description", "quantity", "unit_price"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a consensus BOQ from repeated MinerU extractions")
    parser.add_argument("inputs", nargs="+", type=Path, help="Two or more *.extracted.json files")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if len(args.inputs) < 2:
        parser.error("at least two extraction files are required")
    runs = [json.loads(path.read_text(encoding="utf-8")).get("boq", []) for path in args.inputs]
    counts = Counter(item_key for rows in runs for item_key in {key(item) for item in rows})
    accepted = []
    seen = set()
    for item in runs[0]:
        item_key = key(item)
        if counts[item_key] == len(runs) and item_key not in seen:
            accepted.append(item)
            seen.add(item_key)
    report = {
        "run_count": len(runs),
        "accepted_boq": accepted,
        "accepted_count": len(accepted),
        "unstable_key_count": sum(1 for count in counts.values() if count != len(runs)),
        "acceptance_rate": round(len(accepted) / max(1, len({key(item) for item in runs[0]})), 4),
        "rule": "A BOQ row is accepted only when its normalized name, description, quantity, and unit price occur in every run.",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "accepted_boq"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
