#!/usr/bin/env python3
"""Offline quick demo for predmarket-normalizer.

Runs entirely on the fixture data defined in this file: no network,
no accounts, no keys.

Part 1 normalizes two raw books into the unified L2 schema and shows
the derived top-of-book fields and quality flags.

Part 2 runs the NegRisk group analysis twice on identical prices:
once for a closed group and once for an open (augmented) group. Only
the closed group may alert; the open group must not, because the
venue can still add outcomes and the visible legs are not a complete
set.

Run:  python3 examples/quick_demo.py
Exit code 0 means every demo assertion held.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from predmarket_normalizer import negrisk
from predmarket_normalizer.schema import build_record

FIXED_TS = "2026-01-01T00:00:00+00:00"


def demo_normalization():
    print("== Part 1: normalization into the unified L2 schema ==")
    record = build_record(
        platform="polymarket",
        market_id="1",
        slug="rain-tomorrow",
        title="Will it rain tomorrow?",
        outcome="Yes",
        token_id="111",
        raw_bids=[{"price": 0.38, "size": 100}, {"price": 0.39, "size": 50}],
        raw_asks=[{"price": 0.42, "size": 70}, {"price": 0.41, "size": 30}],
        source="fixture://clob-book/111",
        timestamp=FIXED_TS,
    )
    print(json.dumps(record, indent=1))
    assert record["best_bid"] == 0.39
    assert record["best_ask"] == 0.41
    assert record["quality_flags"] == []

    empty = build_record(
        platform="limitless",
        market_id="7",
        slug="stub-mkt",
        title="Stub market",
        outcome="Yes",
        token_id="999",
        raw_bids=[],
        raw_asks=[],
        source="fixture://limitless-book/stub-mkt",
        placeholder_hint=True,
        timestamp=FIXED_TS,
    )
    print("empty-book record quality_flags:", empty["quality_flags"])
    assert "EMPTY_BOOK" in empty["quality_flags"]
    assert "PLACEHOLDER_PRICE" in empty["quality_flags"]
    print("normalization demo: OK")
    print()


def fixture_leg(idx, ask, augmented=False, gid="0xGROUP"):
    return {
        "id": str(idx),
        "question": "Candidate %d?" % idx,
        "groupItemTitle": "Candidate %d" % idx,
        "negRisk": True,
        "negRiskAugmented": augmented,
        "negRiskMarketID": gid,
        "bestAsk": ask,
        "clobTokenIds": "[\"tok%d\"]" % idx,
        "outcomes": "[\"Yes\", \"No\"]",
        "closed": False,
        "active": True,
        "acceptingOrders": True,
        "feesEnabled": True,
        "feeSchedule": {"rate": 0},
    }


def fixture_book(ask, size):
    return {"bids": [{"price": "0.01", "size": "1"}],
            "asks": [{"price": str(ask), "size": str(size)}]}


def demo_negrisk():
    print("== Part 2: NegRisk scan, closed group vs open group ==")
    books = {"tok1": fixture_book(0.40, 500),
             "tok2": fixture_book(0.30, 40),
             "tok3": fixture_book(0.25, 900)}

    closed_legs = [fixture_leg(1, 0.40), fixture_leg(2, 0.30),
                   fixture_leg(3, 0.25)]
    closed = negrisk.analyze_group("0xGROUP", closed_legs, books)
    print("closed group: sum_best_ask=%s group_type=%s alert=%s"
          % (closed["sum_best_ask"], closed["group_type"], closed["alert"]))
    assert closed["complete"] is True
    assert closed["group_type"] == "closed"
    assert closed["alert"] is True
    assert closed["bottleneck_leg"]["best_ask_size"] == 40.0

    open_legs = [fixture_leg(1, 0.40), fixture_leg(2, 0.30),
                 fixture_leg(3, 0.25, augmented=True)]
    opened = negrisk.analyze_group("0xGROUP", open_legs, books)
    print("open group:   sum_best_ask=%s group_type=%s alert=%s"
          % (opened["sum_best_ask"], opened["group_type"], opened["alert"]))
    assert opened["neg_risk_augmented"] is True
    assert opened["group_type"] == "open"
    assert opened["alert"] is False
    print("negrisk demo: OK (open group correctly produced no alert)")
    print()


def main():
    demo_normalization()
    demo_negrisk()
    print("quick_demo: all assertions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
