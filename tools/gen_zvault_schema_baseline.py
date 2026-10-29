#!/usr/bin/env python3
"""旧スナップショット実物から zvault export のスキーマ基準 (パス+型のみ) を作る。

t_12ebbaaf 再提出分。export_zvault_snapshot.py は生成物のスキーマをこの基準と
機械的に比較し、差分があれば non-zero で落ちる (キー契約の自動保証)。

基準の作り方 (旧Zaimスナップ実物が手元にあるとき; 金額等の値は保存しない):
    python3 tools/gen_zvault_schema_baseline.py /var/lib/zvault/portfolio_snapshot.json.zaim-final-20261029
    python3 tools/gen_zvault_schema_baseline.py <別の実物> --out tools/zvault_snapshot_schema.json

配列は [] に正規化する (全要素を再帰し子キーは和集合・型も和集合)。
2026-10-30 時点の旧実物は 201 パス。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(TOOLS_DIR, "zvault_snapshot_schema.json")


def schema(value, path="$", result=None):
    """export_zvault_snapshot.py / 独立レビュー検証器と同一の正規化。"""
    if result is None:
        result = {}
    result.setdefault(path, set()).add(type(value).__name__)
    if isinstance(value, dict):
        for key, child in value.items():
            schema(child, path + "." + key, result)
    elif isinstance(value, list):
        for child in value:
            schema(child, path + "[]", result)
    return result


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="旧スナップ実物 → スキーマ基準 (パス+型)")
    p.add_argument("old_json", help="基準となるスナップショットJSONの実物")
    p.add_argument("--out", default=DEFAULT_OUT)
    args = p.parse_args(argv)

    with open(args.old_json, encoding="utf-8") as f:
        data = json.load(f)
    s = schema(data)
    payload = json.dumps({k: sorted(v) for k, v in sorted(s.items())},
                         ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(payload)
    print(f"OK: {len(s)} paths -> {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
