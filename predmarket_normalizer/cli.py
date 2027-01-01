"""Command line interface for predmarket-normalizer.

Usage:
  python3 -m predmarket_normalizer.cli snapshot --platform all --limit 10 --out snap.json
  python3 -m predmarket_normalizer.cli scan --limit 500 --threshold 0.98 --out scan.json
  python3 -m predmarket_normalizer.cli json --in snap.json

Fail-closed contract: any fetch or parse failure prints the error to
stderr and exits with code 2; no output file is created or modified.
Successful runs write output atomically (temp file plus rename).
"""

import argparse
import json
import os
import sys

from . import limitless, negrisk, polymarket
from .errors import NormalizeError
from .http_client import HttpClient
from .schema import bucket_counts


def _dumps(payload):
    """Serialize completely before anything is written. NaN and infinity
    raise ValueError, because they are not valid JSON."""
    return json.dumps(payload, ensure_ascii=False, indent=1,
                      allow_nan=False) + "\n"


def _write_text_atomic(path, text):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp_path, path)


def _emit(payload, out_path):
    text = _dumps(payload)
    if out_path:
        _write_text_atomic(out_path, text)
    else:
        sys.stdout.write(text)


def cmd_snapshot(args):
    http = HttpClient(timeout=args.timeout)
    records = []
    lx_stats = {}
    if args.platform in ("polymarket", "all"):
        records.extend(polymarket.snapshot(http, limit=args.limit))
    if args.platform in ("limitless", "all"):
        records.extend(limitless.snapshot(http, limit=args.limit,
                                          stats=lx_stats))
    flag_counts = {}
    for rec in records:
        for flag in rec["quality_flags"]:
            flag_counts[flag] = flag_counts.get(flag, 0) + 1
    payload = {
        "kind": "snapshot",
        "record_count": len(records),
        "quality_flag_counts": flag_counts,
        "quality_bucket_counts": bucket_counts(records),
        "records": records,
    }
    if lx_stats:
        payload["limitless_stats"] = lx_stats
    _emit(payload, args.out)
    return 0


def cmd_scan(args):
    http = HttpClient(timeout=args.timeout)
    payload = {"kind": "negrisk_scan"}
    payload.update(negrisk.scan(http, limit=args.limit,
                                threshold=args.threshold))
    _emit(payload, args.out)
    return 0


def cmd_json(args):
    with open(args.infile, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    _emit(payload, None)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="predmarket-normalizer",
        description="Read-only prediction market book normalizer "
                    "and NegRisk deviation monitor.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="fetch and normalize books")
    p_snap.add_argument("--platform", choices=["polymarket", "limitless", "all"],
                        default="all")
    p_snap.add_argument("--limit", type=int, default=10)
    p_snap.add_argument("--out", default=None)
    p_snap.add_argument("--timeout", type=int, default=30)
    p_snap.set_defaults(func=cmd_snapshot)

    p_scan = sub.add_parser("scan", help="NegRisk group deviation scan")
    p_scan.add_argument("--limit", type=int, default=500)
    p_scan.add_argument("--threshold", type=float,
                        default=negrisk.DEFAULT_THRESHOLD)
    p_scan.add_argument("--out", default=None)
    p_scan.add_argument("--timeout", type=int, default=30)
    p_scan.set_defaults(func=cmd_scan)

    p_json = sub.add_parser("json", help="validate and re-emit a JSON export")
    p_json.add_argument("--in", dest="infile", required=True)
    p_json.set_defaults(func=cmd_json)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except NormalizeError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
