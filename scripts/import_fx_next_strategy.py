#!/usr/bin/env python3
"""Translate one reviewed fx-next golden profile into a review-only draft (CLI shell).

The implementation lives in fx.external.fx_next_import; the emitted strategy only runs on
the fx-next compatible backend (fx.external.fx_next_fill), not on the local engine.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from fx.external.fx_next_import import (  # noqa: E402,F401  re-exported for callers of this script module
    EXPECTED_RULE, EXPECTED_RULE_SHA256, PROFILE_ID, RULESHEET, STRATEGY, UPSTREAM_HASHES, UniqueLoader,
    _components, _is_profile, _normalize_yaml_keys, _same_shape, _shape_differences, sha256, translate,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rule", required=True, type=Path, help="reviewed fx-next rule.yaml")
    parser.add_argument("--output", required=True, type=Path, help="new local draft directory; must not exist")
    parser.add_argument("--upstream-root", type=Path, help="optional checkout root; fingerprints are verified")
    args = parser.parse_args()
    try:
        destination = translate(args.rule, args.output, args.upstream_root)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
