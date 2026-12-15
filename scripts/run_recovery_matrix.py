#!/usr/bin/env python3
"""Run the isolated ATLAS crash/replay matrix and emit JSON evidence."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from tests.faults.crash_matrix.matrix import build_matrix, run_matrix  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case-id",
        action="append",
        dest="case_ids",
        help="run one catalog case; repeat to select a bounded subset",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write JSON evidence to this exact path instead of stdout",
    )
    parser.add_argument(
        "--list-cases",
        action="store_true",
        help="list the catalog as JSON and do not execute it",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.list_cases:
        import json

        payload = {"schema_version": "1.0", "cases": [item.to_dict() for item in build_matrix()]}
        rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    else:
        import asyncio

        try:
            report = asyncio.run(run_matrix(args.case_ids))
        except (KeyError, ValueError) as exc:
            print(f"recovery matrix selection rejected: {exc}", file=sys.stderr)
            return 2
        rendered = report.to_json()
        if not report.to_dict()["summary"]["all_cases_passed"]:
            if args.output is None:
                sys.stdout.write(rendered)
            else:
                args.output.write_text(rendered, encoding="utf-8")
            return 1
    if args.output is None:
        sys.stdout.write(rendered)
    else:
        args.output.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
