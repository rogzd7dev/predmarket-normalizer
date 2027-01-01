"""Unit tests for predmarket-normalizer.

Only the transport layer is faked (recorded HTTP fixtures). All
normalization, grouping, fee math and CLI logic under test is real.
Run with: python3 -W error::ResourceWarning -m unittest discover -s tests
"""

import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from predmarket_normalizer import cli, limitless, negrisk, polymarket, schema
from predmarket_normalizer.errors import NormalizeError
from predmarket_normalizer.http_client import HttpClient


def setUpModule():
    # Retries must not slow the suite down.
    patcher = mock.patch("predmarket_normalizer.http_client.time.sleep")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def body(obj):
    return json.dumps(obj).encode("utf-8")


class FakeTransport:
    """Routes by URL substring; values are (status, bytes) or an
    exception instance to raise."""

    def __init__(self, routes):
        self.routes = routes

    def __call__(self, url, timeout):
        for needle, resp in self.routes.items():
            if needle in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return 404, b"{}"


GAMMA_MARKET = {
    "id": "1",
    "question": "Will it rain tomorrow?",
    "slug": "rain-tomorrow",
    "outcomes": "[\"Yes\", \"No\"]",
    "clobTokenIds": "[\"111\", \"222\"]",
    "bestBid": 0.39,
    "bestAsk": 0.41,
    "negRisk": False,
}

CLOB_BOOK = {
    "bids": [{"price": "0.38", "size": "100"}, {"price": "0.39", "size": "50"}],
    "asks": [{"price": "0.42", "size": "70"}, {"price": "0.41", "size": "30"}],
}


def gamma_http(markets, books=None):
    routes = {"gamma-api.polymarket.com/markets": (200, body(markets))}
    for token_id, book in (books or {}).items():
        routes["book?token_id=%s" % token_id] = (200, body(book))
    return HttpClient(transport=FakeTransport(routes))


class PolymarketNormalizeTest(unittest.TestCase):
    def test_best_levels_and_sorting(self):
        http = gamma_http([GAMMA_MARKET], {"111": CLOB_BOOK, "222": CLOB_BOOK})
        records = polymarket.snapshot(http, limit=5)
        self.assertEqual(len(records), 2)
        yes = records[0]
        self.assertEqual(yes["outcome"], "Yes")
        self.assertEqual(yes["best_bid"], 0.39)
        self.assertEqual(yes["best_bid_size"], 50.0)
        self.assertEqual(yes["best_ask"], 0.41)
        self.assertEqual(yes["best_ask_size"], 30.0)
        self.assertEqual(yes["bids"][0]["price"], 0.39)
        self.assertEqual(yes["asks"][0]["price"], 0.41)
        self.assertEqual(yes["quality_flags"], [])

    def test_malformed_gamma_payload_fails_closed(self):
        http = HttpClient(transport=FakeTransport(
            {"gamma-api": (200, b"not json")}))
        with self.assertRaises(NormalizeError):
            polymarket.snapshot(http, limit=5)

    def test_http_error_fails_closed(self):
        http = HttpClient(transport=FakeTransport(
            {"gamma-api": (500, b"{}")}))
        with self.assertRaises(NormalizeError):
            polymarket.snapshot(http, limit=5)

    def test_network_failure_fails_closed(self):
        http = HttpClient(transport=FakeTransport(
            {"gamma-api": NormalizeError("network failure")}))
        with self.assertRaises(NormalizeError):
            polymarket.snapshot(http, limit=5)

    def test_book_failure_flags_record_not_crash(self):
        http = gamma_http([GAMMA_MARKET], {})
        records = polymarket.snapshot(http, limit=5)
        self.assertIn("BOOK_FETCH_FAILED", records[0]["quality_flags"])
        self.assertIn("EMPTY_BOOK", records[0]["quality_flags"])


LX_PLACEHOLDER = {
    "id": 7, "slug": "stub-mkt", "title": "Stub market",
    "status": "FUNDED", "expired": False,
    "prices": [0.5, 0.5], "tokens": {"yes": "999", "no": "888"},
}
LX_REAL = {
    "id": 8, "slug": "real-mkt", "title": "Real market",
    "status": "FUNDED", "expired": False,
    "prices": [0.44, 0.56], "tokens": {"yes": "777", "no": "666"},
}
LX_BOOK = {
    "bids": [{"price": 0.43, "size": 1000, "side": "BUY"}],
    "asks": [{"price": 0.45, "size": 2000, "side": "SELL"}],
}


def limitless_http(markets, books):
    routes = {"markets/active": (200, body(
        {"data": markets, "totalMarketsCount": len(markets)}))}
    for slug, book in books.items():
        routes["markets/%s/orderbook" % slug] = (200, body(book))
    return HttpClient(transport=FakeTransport(routes))


class LimitlessNormalizeTest(unittest.TestCase):
    def test_placeholder_and_empty_book_flags(self):
        http = limitless_http([LX_PLACEHOLDER],
                              {"stub-mkt": {"bids": [], "asks": []}})
        records = limitless.snapshot(http, limit=5)
        flags = records[0]["quality_flags"]
        self.assertIn("EMPTY_BOOK", flags)
        self.assertIn("PLACEHOLDER_PRICE", flags)
        self.assertIsNone(records[0]["best_ask"])

    def test_real_book_no_placeholder(self):
        http = limitless_http([LX_REAL], {"real-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual(records[0]["best_bid"], 0.43)
        self.assertEqual(records[0]["best_ask"], 0.45)
        self.assertNotIn("PLACEHOLDER_PRICE", records[0]["quality_flags"])
        self.assertEqual(records[0]["quality_flags"], [])

    def test_malformed_limitless_payload_fails_closed(self):
        http = HttpClient(transport=FakeTransport(
            {"markets/active": (200, body({"nope": []}))}))
        with self.assertRaises(NormalizeError):
            limitless.snapshot(http, limit=5)

    def test_pagination_beyond_venue_page_cap(self):
        # Pages are fixed at 25 entries; a limit of 30 must page
        # through with the same page size on every request.
        page1 = [dict(LX_REAL, id=100 + i, slug="mkt-%d" % i)
                 for i in range(25)]
        page2 = [dict(LX_REAL, id=200 + i, slug="mkt-%d" % (25 + i))
                 for i in range(5)]
        routes = {
            "limit=25&page=1": (200, body(
                {"data": page1, "totalMarketsCount": 30})),
            "limit=25&page=2": (200, body(
                {"data": page2, "totalMarketsCount": 30})),
            "/orderbook": (200, body(LX_BOOK)),
        }
        http = HttpClient(transport=FakeTransport(routes))
        records = limitless.snapshot(http, limit=30)
        self.assertEqual(len(records), 30)
        self.assertEqual(records[29]["slug"], "mkt-29")


def leg(idx, ask, augmented=False, gid="0xGROUP", fee_rate=0):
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
        "feeSchedule": {"rate": fee_rate},
    }


def clob_book(ask_price, ask_size):
    """A minimal CLOB book whose best ask is (ask_price, ask_size)."""
    return {"bids": [{"price": "0.01", "size": "1"}],
            "asks": [{"price": str(ask_price), "size": str(ask_size)}]}


def books_for(legs_asks_sizes):
    """Map token id -> CLOB book from (idx, ask, size) triples."""
    return {"tok%d" % idx: clob_book(ask, size)
            for idx, ask, size in legs_asks_sizes}


class NegRiskTest(unittest.TestCase):
    def test_closed_group_alert_and_bottleneck(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertTrue(result["complete"])
        self.assertIs(result["neg_risk_augmented"], False)
        self.assertEqual(result["group_state"], "closed")
        self.assertTrue(result["fee_known"])
        self.assertEqual(result["sum_best_ask"], 0.95)
        self.assertTrue(result["alert"])
        self.assertEqual(result["bottleneck_leg"]["best_ask_size"], 40.0)

    def test_augmented_group_never_alerts(self):
        # Regression for the open-group false positives: identical
        # prices, but the group is open, so no closed-set alert may
        # fire.
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25, augmented=True)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertTrue(result["neg_risk_augmented"])
        self.assertEqual(result["group_type"], "open")
        self.assertEqual(result["group_state"], "open")
        self.assertFalse(result["alert"])

    def test_fee_reduces_net_deviation(self):
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        free_legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        feed_legs = [leg(1, 0.40, fee_rate=0.5), leg(2, 0.30, fee_rate=0.5),
                     leg(3, 0.25, fee_rate=0.5)]
        free = negrisk.analyze_group("0xGROUP", free_legs, books)
        feed = negrisk.analyze_group("0xGROUP", feed_legs, books)
        self.assertEqual(free["fee_total"], 0.0)
        self.assertGreater(feed["net_sum"], free["net_sum"])
        self.assertLess(feed["net_deviation"], free["net_deviation"])
        self.assertFalse(feed["alert"])

    def test_incomplete_group_never_alerts(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (3, 0.25, 900)])
        books["tok2"] = None
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertFalse(result["complete"])
        self.assertFalse(result["alert"])

    def test_scan_end_to_end_with_fake_transport(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        event = {"id": "e1", "slug": "evt", "negRiskAugmented": False,
                 "markets": legs}
        routes = {"gamma-api.polymarket.com/events": (200, body([event]))}
        for token_id, book in books.items():
            routes["book?token_id=%s" % token_id] = (200, body(book))
        http = HttpClient(transport=FakeTransport(routes))
        payload = negrisk.scan(http, limit=10)
        self.assertEqual(payload["groups_found"], 1)
        self.assertEqual(payload["alerts"], 1)
        group = payload["groups"][0]
        self.assertEqual(group["expected_legs"], 3)
        self.assertEqual(group["actual_legs"], 3)

    def test_nested_events_augmented_group_never_alerts(self):
        # Regression: Gamma /markets nests negRiskAugmented
        # under leg.events[*]; the market top level flag is empty
        # there, and the group must still be classified open.
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            entry["negRiskAugmented"] = None
            entry["events"] = [{"negRiskAugmented": True}]
            legs.append(entry)
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertTrue(result["neg_risk_augmented"])
        self.assertEqual(result["group_type"], "open")
        self.assertFalse(result["alert"])
        self.assertTrue(all(row["neg_risk_augmented"]
                            for row in result["legs"]))

    def test_scan_events_pagination_does_not_truncate_legs(self):
        # Regression: a group hosted on the third /events page
        # must arrive with its full leg set (61 legs) and a sum over
        # all legs, not a single-page cut.
        big_legs = [leg(i, 0.02, gid="0xBIG") for i in range(1, 62)]
        filler = [{"id": "f%d" % i, "slug": "filler-%d" % i,
                   "negRiskAugmented": False, "markets": []}
                  for i in range(119)]
        big_event = {"id": "big", "slug": "big-event",
                     "negRiskAugmented": False, "markets": big_legs}
        page3 = [big_event] + filler[100:]
        routes = {
            "events?limit=50&offset=0": (200, body(filler[:50])),
            "events?limit=50&offset=50": (200, body(filler[50:100])),
            "events?limit=50&offset=100": (200, body(page3)),
            "book?token_id=": (200, body(clob_book(0.02, 10))),
        }
        http = HttpClient(transport=FakeTransport(routes))
        payload = negrisk.scan(http, limit=120)
        self.assertEqual(payload["events_scanned"], 120)
        self.assertEqual(payload["groups_found"], 1)
        group = payload["groups"][0]
        self.assertEqual(group["leg_count"], 61)
        self.assertEqual(group["expected_legs"], 61)
        self.assertEqual(group["actual_legs"], 61)
        self.assertEqual(group["sum_best_ask"], 1.22)


LX_CHILD_A = {
    "id": 21, "slug": "child-a", "title": "Child A",
    "marketType": "group", "tradeType": "clob",
    "status": "FUNDED", "expired": False,
    "prices": [0.5, 0.5], "tokens": {"yes": "1111", "no": "2222"},
}
LX_CHILD_B = {
    "id": 22, "slug": "child-b", "title": "Child B",
    "marketType": "group", "tradeType": "clob",
    "status": "FUNDED", "expired": False,
    "prices": [0.44, 0.56], "tokens": {"yes": "3333", "no": "4444"},
}
LX_GROUP = {
    "id": 20, "slug": "group-parent", "title": "Group parent",
    "marketType": "group", "tradeType": "clob",
    "prices": [0.5, 0.5], "tokens": {"yes": "000", "no": "001"},
    "markets": [LX_CHILD_A, LX_CHILD_B],
}
LX_AMM = {
    "id": 30, "slug": "amm-mkt", "title": "AMM market",
    "marketType": "single", "tradeType": "amm",
    "status": "FUNDED", "expired": False,
    "prices": [0.40, 0.60], "tokens": {"yes": "5555", "no": "6666"},
}


class LimitlessGroupAndAmmTest(unittest.TestCase):
    def test_group_parent_expands_to_children_no_fetch_failed(self):
        # Regression: a group parent container has no book of its own
        # (its endpoint answers 404). It must be expanded into its
        # child markets, each fetched by its own slug, and no record
        # may carry BOOK_FETCH_FAILED for the container.
        http = limitless_http(
            [LX_GROUP],
            {"child-a": {"bids": [], "asks": []}, "child-b": LX_BOOK})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual([r["slug"] for r in records],
                         ["child-a", "child-b"])
        for rec in records:
            self.assertNotIn("BOOK_FETCH_FAILED", rec["quality_flags"])
        self.assertEqual(records[1]["best_bid"], 0.43)
        self.assertEqual(records[1]["best_ask"], 0.45)

    def test_group_parent_slug_is_never_fetched(self):
        # The fake transport answers 404 for any unlisted slug, so a
        # fetch of the parent slug would surface as BOOK_FETCH_FAILED
        # on some record; the expansion must avoid it entirely.
        http = limitless_http([LX_GROUP], {"child-a": LX_BOOK,
                                           "child-b": LX_BOOK})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual(len(records), 2)
        self.assertNotIn("group-parent", [r["slug"] for r in records])

    def test_childless_group_contributes_no_record(self):
        empty_group = dict(LX_GROUP, slug="empty-group", markets=[])
        http = limitless_http([empty_group], {})
        self.assertEqual(limitless.snapshot(http, limit=5), [])

    def test_amm_market_flagged_separately_not_fetch_failed(self):
        # Regression: AMM markets have no order book by design. They
        # must carry AMM_MARKET and must not count as fetch failures,
        # even though the fake transport would 404 their book slug.
        http = limitless_http([LX_AMM], {})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual(len(records), 1)
        flags = records[0]["quality_flags"]
        self.assertIn("AMM_MARKET", flags)
        self.assertNotIn("BOOK_FETCH_FAILED", flags)

    def test_real_book_failure_still_counts_as_fetch_failed(self):
        # A plain clob market whose book request fails (404 from the
        # fake transport) must still be flagged BOOK_FETCH_FAILED.
        http = limitless_http([LX_REAL], {})
        records = limitless.snapshot(http, limit=5)
        self.assertIn("BOOK_FETCH_FAILED", records[0]["quality_flags"])
        self.assertEqual(schema.bucket_counts(records)["fetch_failed"], 1)


class BucketCountsTest(unittest.TestCase):
    def _records(self):
        http = limitless_http(
            [LX_GROUP, LX_REAL, LX_AMM,
             dict(LX_REAL, id=9, slug="one-sided")],
            {"child-a": {"bids": [], "asks": []},
             "child-b": LX_BOOK,
             "real-mkt": LX_BOOK,
             "one-sided": {"bids": LX_BOOK["bids"], "asks": []}})
        return limitless.snapshot(http, limit=10)

    def test_buckets_mutually_exclusive_and_sum_to_total(self):
        records = self._records()
        counts = schema.bucket_counts(records)
        self.assertEqual(sum(counts.values()), len(records))
        # Every record classifies into exactly one bucket.
        per_record = [schema.classify_bucket(r) for r in records]
        self.assertEqual(len(per_record), len(records))
        for name in schema.ALL_BUCKETS:
            self.assertEqual(counts[name], per_record.count(name))

    def test_bucket_priority_order(self):
        # fetch_failed beats empty_placeholder: a failed record also
        # has an empty book but must land in fetch_failed only.
        failed = {"quality_flags": ["BOOK_FETCH_FAILED", "EMPTY_BOOK",
                                     "PLACEHOLDER_PRICE"]}
        self.assertEqual(schema.classify_bucket(failed), "fetch_failed")
        empty = {"quality_flags": ["EMPTY_BOOK", "PLACEHOLDER_PRICE"]}
        self.assertEqual(schema.classify_bucket(empty),
                         "empty_placeholder")
        one_sided = {"quality_flags": ["SINGLE_SIDED"]}
        self.assertEqual(schema.classify_bucket(one_sided),
                         "single_sided")
        clean = {"quality_flags": []}
        self.assertEqual(schema.classify_bucket(clean), "two_sided")
        crossed = {"quality_flags": ["CROSSED_BOOK"]}
        self.assertEqual(schema.classify_bucket(crossed), "two_sided")
        # AMM markets get their own bucket, ahead of empty_placeholder:
        # an AMM record also carries an empty book but must not be
        # counted as an empty placeholder.
        amm = {"quality_flags": ["AMM_MARKET", "EMPTY_BOOK"]}
        self.assertEqual(schema.classify_bucket(amm), "amm")

    def test_bucket_distribution_on_mixed_fixture(self):
        records = self._records()
        counts = schema.bucket_counts(records)
        # child-a: empty placeholder book; child-b and real-mkt:
        # two_sided; amm-mkt: amm (its own bucket, not
        # empty_placeholder); one-sided: single_sided. No fetch
        # failures.
        self.assertEqual(counts, {"two_sided": 2, "single_sided": 1,
                                  "empty_placeholder": 1,
                                  "fetch_failed": 0, "amm": 1,
                                  "malformed": 0})
        self.assertEqual(sum(counts.values()), 5)


class CliTest(unittest.TestCase):
    def test_snapshot_fail_closed_writes_no_file(self):
        bad_client = HttpClient(transport=FakeTransport(
            {"gamma-api": (503, b"{}"), "limitless": (503, b"{}")}))
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "snap.json")
            with mock.patch.object(cli, "HttpClient", return_value=bad_client):
                code = cli.main(["snapshot", "--platform", "polymarket",
                                 "--out", out])
            self.assertEqual(code, 2)
            self.assertFalse(os.path.exists(out))

    def test_json_subcommand_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "in.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"kind": "snapshot", "record_count": 0}, fh)
            code = cli.main(["json", "--in", path])
            self.assertEqual(code, 0)

    def test_json_subcommand_missing_file_fails(self):
        code = cli.main(["json", "--in", "/nonexistent/nope.json"])
        self.assertEqual(code, 2)


class LimitlessPaginationHardeningTest(unittest.TestCase):
    """L1: fixed page size, slug dedupe, no-progress failure."""

    def _page(self, slugs, total):
        entries = [dict(LX_REAL, id=1000 + i, slug=s)
                   for i, s in enumerate(slugs)]
        return {"data": entries, "totalMarketsCount": total}

    def test_page_size_is_fixed_at_25(self):
        seen_urls = []
        make_page = self._page

        class RecordingTransport:
            def __call__(self, url, timeout):
                seen_urls.append(url)
                if "page=1" in url:
                    return 200, body(make_page(
                        ["s%02d" % i for i in range(25)], 30))
                return 200, body(make_page(
                    ["s%02d" % i for i in range(25, 30)], 30))

        http = HttpClient(transport=RecordingTransport())
        markets = limitless.LimitlessClient(http).fetch_active_markets(
            limit=30)
        self.assertEqual(len(markets), 30)
        active_urls = [u for u in seen_urls if "markets/active" in u]
        self.assertEqual(len(active_urls), 2)
        for url in active_urls:
            self.assertIn("limit=25", url)

    def test_duplicate_slugs_across_pages_are_deduped(self):
        page1 = ["s%02d" % i for i in range(25)]
        page2 = ["s23", "s24", "s25", "s26", "s27"]
        routes = {
            "limit=25&page=1": (200, body(self._page(page1, 28))),
            "limit=25&page=2": (200, body(self._page(page2, 28))),
        }
        http = HttpClient(transport=FakeTransport(routes))
        markets = limitless.LimitlessClient(http).fetch_active_markets(
            limit=28)
        slugs = [m["slug"] for m in markets]
        self.assertEqual(len(slugs), 28)
        self.assertEqual(len(set(slugs)), 28)

    def test_page_with_no_new_entries_fails_closed(self):
        page = ["s%02d" % i for i in range(25)]
        routes = {
            "limit=25&page=1": (200, body(self._page(page, 100))),
            "limit=25&page=2": (200, body(self._page(page, 100))),
        }
        http = HttpClient(transport=FakeTransport(routes))
        with self.assertRaises(NormalizeError) as ctx:
            limitless.LimitlessClient(http).fetch_active_markets(limit=50)
        self.assertEqual(ctx.exception.error_type, "no_progress")


class LimitlessStatusGateTest(unittest.TestCase):
    """L2: only FUNDED and non-expired markets are book-fetched."""

    def test_non_funded_market_is_skipped(self):
        resolved = dict(LX_REAL, slug="resolved-mkt", status="RESOLVED")
        stats = {}
        http = limitless_http([resolved], {"resolved-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(stats["skipped_status"], 1)
        self.assertEqual(stats["book_fetches"], 0)

    def test_expired_funded_market_is_skipped(self):
        expired = dict(LX_REAL, slug="expired-mkt", expired=True)
        stats = {}
        http = limitless_http([expired], {"expired-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(stats["skipped_expired"], 1)

    def test_missing_status_counts_as_unknown_skip(self):
        nostatus = dict(LX_REAL, slug="nostatus-mkt")
        del nostatus["status"]
        stats = {}
        http = limitless_http([nostatus], {"nostatus-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(stats["skipped_unknown_status"], 1)


class LimitlessGroupMetaTest(unittest.TestCase):
    """L3: empty groups, malformed entries, child context."""

    def test_empty_group_counts_as_skipped_empty_group(self):
        empty_group = dict(LX_GROUP, slug="empty-group", markets=[])
        stats = {}
        http = limitless_http([empty_group], {})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(stats["skipped_empty_group"], 1)

    def test_non_dict_entry_counts_as_malformed(self):
        stats = {}
        http = limitless_http(["not-a-market", LX_REAL],
                              {"real-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(len(records), 1)
        self.assertEqual(stats["malformed"], 1)

    def test_child_inherits_container_context(self):
        child = dict(LX_CHILD_B)
        del child["tradeType"]
        parent = dict(LX_GROUP, markets=[child])
        http = limitless_http([parent], {"child-b": LX_BOOK})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["group_slug"], "group-parent")
        self.assertEqual(record["group_title"], "Group parent")
        self.assertEqual(record["best_ask"], 0.45)


class LimitlessFailureContextTest(unittest.TestCase):
    """L4: structured status codes and per-record failure context."""

    def test_http_error_carries_status_code(self):
        http = HttpClient(transport=FakeTransport({"x": (404, b"{}")}))
        with self.assertRaises(NormalizeError) as ctx:
            http.get_json("https://example.invalid/x")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.error_type, "http_error")

    def test_network_error_carries_error_type(self):
        from predmarket_normalizer import http_client
        with mock.patch.object(
                urllib.request, "urlopen",
                side_effect=urllib.error.URLError("down")):
            with self.assertRaises(NormalizeError) as ctx:
                http_client.urllib_transport("https://example.invalid/x", 5)
        self.assertIsNone(ctx.exception.status_code)
        self.assertEqual(ctx.exception.error_type, "network_error")

    def test_failed_fetch_keeps_record_and_batch_continues(self):
        stats = {}
        http = limitless_http([LX_REAL, dict(LX_REAL, id=9,
                                             slug="gone-mkt")],
                              {"real-mkt": LX_BOOK})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(len(records), 2)
        ok, failed = records
        self.assertEqual(ok["fetch_status_code"], 200)
        self.assertIsNone(ok["fetch_error_type"])
        self.assertIn("BOOK_FETCH_FAILED", failed["quality_flags"])
        self.assertEqual(failed["fetch_status_code"], 404)
        self.assertEqual(failed["fetch_error_type"], "http_error")
        self.assertEqual(stats["book_status_codes"], {"200": 1, "404": 1})

    def test_empty_slug_fails_validation_without_fetch(self):
        slugless = dict(LX_REAL, slug="")
        stats = {}
        http = limitless_http([slugless], {})
        records = limitless.snapshot(http, limit=5, stats=stats)
        self.assertEqual(len(records), 1)
        self.assertIn("BOOK_FETCH_FAILED", records[0]["quality_flags"])
        self.assertIsNone(records[0]["fetch_status_code"])
        self.assertEqual(records[0]["fetch_error_type"], "validation")
        self.assertEqual(stats["book_fetches"], 0)


class LimitlessDecimalsTest(unittest.TestCase):
    """L5: sizes are converted with the collateral token decimals."""

    def _record(self, market, book):
        http = limitless_http([market], {market["slug"]: book})
        return limitless.snapshot(http, limit=5)[0]

    def test_six_decimals_conversion(self):
        market = dict(LX_REAL, collateralToken={"decimals": 6})
        book = {"bids": [{"price": 0.43, "size": 1500000}],
                "asks": [{"price": 0.45, "size": 2500000}]}
        record = self._record(market, book)
        self.assertEqual(record["best_bid_size"], 1.5)
        self.assertEqual(record["best_ask_size"], 2.5)
        self.assertEqual(record["collateral_decimals"], 6)

    def test_eighteen_decimals_conversion(self):
        market = dict(LX_REAL, collateralToken={"decimals": 18})
        book = {"bids": [{"price": 0.43, "size": 3000000000000000000}],
                "asks": [{"price": 0.45, "size": 1000000000000000000}]}
        record = self._record(market, book)
        self.assertEqual(record["best_bid_size"], 3.0)
        self.assertEqual(record["best_ask_size"], 1.0)

    def test_missing_collateral_token_defaults_to_six(self):
        book = {"bids": [{"price": 0.43, "size": 1234567}],
                "asks": [{"price": 0.45, "size": 2000000}]}
        record = self._record(dict(LX_REAL), book)
        self.assertEqual(record["best_bid_size"], 1.234567)
        self.assertEqual(record["collateral_decimals"], 6)


class NegRiskHardeningTest(unittest.TestCase):
    """N1-N6: fees, CLOB-only prices, leg accounting, state, tokens."""

    def test_n1_unknown_fee_blocks_alert(self):
        # feesEnabled true but no feeSchedule: the venue says fees
        # apply but does not disclose them, so the fee is unknown
        # and the group can never alert. (The feesEnabled false /
        # no schedule case is different: it is a known zero fee and
        # is covered by the dedicated fee-case tests below.)
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            entry["feesEnabled"] = True
            del entry["feeSchedule"]
            legs.append(entry)
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertFalse(result["fee_known"])
        self.assertEqual(result["group_state"], "closed")
        self.assertTrue(result["complete"])
        self.assertFalse(result["alert"])

    def test_n2_book_price_wins_over_gamma_price(self):
        # Gamma claims a cheap 0.10 ask; the CLOB book says 0.40.
        # The deviation math must use the book, so no alert fires.
        legs = [leg(1, 0.10), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertEqual(result["legs"][0]["gamma_best_ask"], 0.10)
        self.assertEqual(result["legs"][0]["best_ask"], 0.40)
        self.assertEqual(result["sum_best_ask"], 0.95)

    def test_n2_invalid_book_levels_are_rejected(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        bad = {"bids": [], "asks": [{"price": "1.5", "size": "10"}]}
        zero = {"bids": [], "asks": [{"price": "0.30", "size": "0"}]}
        nan = {"bids": [], "asks": [{"price": "nan", "size": "10"}]}
        books = {"tok1": bad, "tok2": zero, "tok3": nan}
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertFalse(result["complete"])
        self.assertFalse(result["alert"])
        self.assertTrue(any(r.startswith("missing_best_ask")
                            for r in result["incomplete_reasons"]))

    def test_n3_expected_legs_mismatch_marks_incomplete(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books,
                                       expected_legs=4)
        self.assertFalse(result["complete"])
        self.assertTrue(any(r.startswith("leg_count_mismatch")
                            for r in result["incomplete_reasons"]))
        self.assertFalse(result["alert"])

    def test_n3_duplicate_and_too_few_legs(self):
        books = books_for([(1, 0.40, 500), (2, 0.30, 40)])
        dup = negrisk.analyze_group(
            "0xGROUP", [leg(1, 0.40), leg(1, 0.40)], books)
        self.assertFalse(dup["complete"])
        self.assertIn("duplicate_legs", dup["incomplete_reasons"])
        single = negrisk.analyze_group("0xGROUP", [leg(1, 0.40)], books)
        self.assertFalse(single["complete"])
        self.assertTrue(any(r.startswith("too_few_legs")
                            for r in single["incomplete_reasons"]))

    def test_n4_unknown_state_blocks_alert(self):
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            for field in ("closed", "active", "acceptingOrders"):
                del entry[field]
            legs.append(entry)
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertEqual(result["group_state"], "unknown")
        self.assertFalse(result["alert"])

    def test_n4_closed_market_field_blocks_alert(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        legs[1]["closed"] = True
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertEqual(result["group_state"], "unknown")
        self.assertFalse(result["alert"])

    def test_n5_yes_token_matched_by_outcomes(self):
        flipped = leg(1, 0.30)
        flipped["outcomes"] = "[\"No\", \"Yes\"]"
        flipped["clobTokenIds"] = "[\"tokNo\", \"tokYes\"]"
        legs = [flipped, leg(2, 0.30)]
        books = {"tokNo": clob_book(0.01, 999),
                 "tokYes": clob_book(0.30, 100),
                 "tok2": clob_book(0.30, 100)}
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertEqual(result["legs"][0]["best_ask"], 0.30)
        self.assertEqual(result["sum_best_ask"], 0.60)
        self.assertTrue(result["complete"])

    def test_n6_scan_keeps_fetch_failure_reason(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        event = {"id": "e1", "slug": "evt", "negRiskAugmented": False,
                 "markets": legs}
        routes = {
            "gamma-api.polymarket.com/events": (200, body([event])),
            "book?token_id=tok1": (200, body(clob_book(0.40, 500))),
            "book?token_id=tok3": (200, body(clob_book(0.25, 900))),
        }
        http = HttpClient(transport=FakeTransport(routes))
        payload = negrisk.scan(http, limit=10)
        group = payload["groups"][0]
        self.assertFalse(group["complete"])
        self.assertFalse(group["alert"])
        self.assertEqual(len(group["fetch_failures"]), 1)
        failure = group["fetch_failures"][0]
        self.assertEqual(failure["token_id"], "tok2")
        self.assertEqual(failure["status_code"], 404)
        self.assertEqual(failure["error_type"], "http_error")


class FeeCaseRegressionTest(unittest.TestCase):
    """A1: the four fee cases, offline, one test per case."""

    def _books(self):
        return books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])

    def test_a1_case1_fees_disabled_no_schedule_is_known_zero(self):
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            entry["feesEnabled"] = False
            del entry["feeSchedule"]
            legs.append(entry)
            self.assertEqual(negrisk.leg_fee(entry), (True, 0.0, 1.0))
        result = negrisk.analyze_group("0xGROUP", legs, self._books())
        self.assertTrue(result["fee_known"])
        self.assertEqual(result["fee_total"], 0.0)
        self.assertEqual(result["net_sum"], result["sum_best_ask"])

    def test_a1_case2_fees_enabled_with_schedule_uses_rate_and_exponent(self):
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            entry["feesEnabled"] = True
            entry["feeSchedule"] = {"rate": 0.5, "exponent": 2}
            legs.append(entry)
            self.assertEqual(negrisk.leg_fee(entry), (True, 0.5, 2.0))
        result = negrisk.analyze_group("0xGROUP", legs, self._books())
        self.assertTrue(result["fee_known"])
        expected = sum(0.5 * (p * (1.0 - p)) ** 2
                       for p in (0.40, 0.30, 0.25))
        self.assertEqual(result["fee_total"], round(expected, 6))
        self.assertEqual(result["net_sum"],
                         round(0.95 + expected, 6))
        # A schedule without an exponent defaults to exponent 1,
        # i.e. fee = rate * price * (1 - price).
        plain = leg(1, 0.40)
        plain["feeSchedule"] = {"rate": 0.5}
        self.assertEqual(negrisk.leg_fee(plain), (True, 0.5, 1.0))

    def test_a1_case3_fees_enabled_no_schedule_is_unknown_no_alert(self):
        legs = []
        for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
            entry = leg(idx, ask)
            entry["feesEnabled"] = True
            del entry["feeSchedule"]
            legs.append(entry)
            self.assertEqual(negrisk.leg_fee(entry),
                             (False, None, None))
        result = negrisk.analyze_group("0xGROUP", legs, self._books())
        self.assertFalse(result["fee_known"])
        self.assertFalse(result["alert"])

    def test_a1_case4_fees_enabled_missing_or_none_is_unknown_no_alert(self):
        for variant in ("missing", "none"):
            legs = []
            for idx, ask in ((1, 0.40), (2, 0.30), (3, 0.25)):
                entry = leg(idx, ask)
                if variant == "missing":
                    del entry["feesEnabled"]
                else:
                    entry["feesEnabled"] = None
                legs.append(entry)
                self.assertEqual(negrisk.leg_fee(entry),
                                 (False, None, None))
            result = negrisk.analyze_group("0xGROUP", legs,
                                           self._books())
            self.assertFalse(result["fee_known"], variant)
            self.assertFalse(result["alert"], variant)


class AlertSixCasesTest(unittest.TestCase):
    """A2: one positive alert case and five single-break controls."""

    def _legs(self):
        # Explicitly not augmented, complete leg set, known zero fee.
        return [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]

    def _books(self):
        return books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])

    def test_a2_positive_closed_complete_group_alerts(self):
        legs = self._legs()
        for entry in legs:
            self.assertIs(entry["negRiskAugmented"], False)
        result = negrisk.analyze_group("0xGROUP", legs,
                                       self._books())
        self.assertIs(result["neg_risk_augmented"], False)
        self.assertTrue(all(row["neg_risk_augmented"] is False
                            for row in result["legs"]))
        self.assertEqual(result["group_state"], "closed")
        self.assertTrue(result["complete"])
        self.assertTrue(result["fee_known"])
        self.assertGreater(result["bottleneck_leg"]["best_ask_size"], 0)
        self.assertLess(result["net_sum"], 0.98)
        self.assertTrue(result["alert"])

    def test_a2_break_missing_leg_no_alert(self):
        books = self._books()
        books["tok2"] = None
        result = negrisk.analyze_group("0xGROUP", self._legs(), books)
        self.assertFalse(result["complete"])
        self.assertFalse(result["alert"])

    def test_a2_break_unknown_fee_no_alert(self):
        legs = self._legs()
        legs[0]["feesEnabled"] = True
        del legs[0]["feeSchedule"]
        result = negrisk.analyze_group("0xGROUP", legs, self._books())
        self.assertFalse(result["fee_known"])
        self.assertFalse(result["alert"])

    def test_a2_break_zero_size_no_alert(self):
        books = self._books()
        books["tok2"] = clob_book(0.30, 0)
        result = negrisk.analyze_group("0xGROUP", self._legs(), books)
        self.assertFalse(result["alert"])

    def test_a2_break_unknown_state_no_alert(self):
        legs = self._legs()
        for entry in legs:
            for field in ("closed", "active", "acceptingOrders"):
                del entry[field]
        result = negrisk.analyze_group("0xGROUP", legs, self._books())
        self.assertEqual(result["group_state"], "unknown")
        self.assertFalse(result["alert"])

    def test_a2_break_net_sum_at_or_above_threshold_no_alert(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.30)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.30, 900)])
        result = negrisk.analyze_group("0xGROUP", legs, books)
        self.assertGreaterEqual(result["net_sum"], 0.98)
        self.assertFalse(result["alert"])


class SummaryAndBucketV4Test(unittest.TestCase):
    """B1/B2/B4: skipped summary, the amm bucket, scan distribution."""

    def test_b1_snapshot_summary_itemizes_every_skip_reason(self):
        resolved = dict(LX_REAL, id=41, slug="resolved-mkt",
                        status="RESOLVED")
        expired = dict(LX_REAL, id=42, slug="expired2-mkt", expired=True)
        nostatus = dict(LX_REAL, id=43, slug="nostatus2-mkt")
        del nostatus["status"]
        # A duplicate leaf slug can only arise from group
        # expansion (the list stage already dedupes top-level
        # slugs): this container carries two children that share
        # one slug, so the second child is a duplicate-slug skip.
        child_a = dict(LX_CHILD_B, id=44, slug="child-x")
        child_b = dict(LX_CHILD_B, id=45, slug="child-x")
        container = dict(LX_GROUP, id=46, slug="grp-x",
                         markets=[child_a, child_b])
        stats = {}
        http = limitless_http(
            [LX_REAL, resolved, expired, nostatus, container],
            {"real-mkt": LX_BOOK, "child-x": LX_BOOK})
        records = limitless.snapshot(http, limit=10, stats=stats)
        self.assertEqual(len(records), 2)
        self.assertEqual(stats["skipped"], {
            "skipped_status": 1,
            "skipped_expired": 1,
            "skipped_unknown_status": 1,
            "skipped_empty_group": 0,
            "skipped_duplicate_slug": 1,
            "malformed": 0,
        })
        self.assertEqual(stats["skipped_total"], 4)
        # records + skipped (leaf stage) == expanded leaf markets
        self.assertEqual(len(records) + stats["skipped_total"],
                         stats["leaf_markets"])

    def test_b2_amm_record_lands_in_amm_bucket_not_empty_placeholder(self):
        http = limitless_http([LX_AMM], {})
        records = limitless.snapshot(http, limit=5)
        self.assertEqual(schema.classify_bucket(records[0]), "amm")
        counts = schema.bucket_counts(records)
        self.assertEqual(counts["amm"], 1)
        self.assertEqual(counts["empty_placeholder"], 0)
        self.assertEqual(sum(counts.values()), len(records))

    def test_b4_scan_reports_group_distribution(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])
        event = {"id": "e1", "slug": "evt", "negRiskAugmented": False,
                 "markets": legs}
        routes = {"gamma-api.polymarket.com/events": (200, body([event]))}
        for token_id, book in books.items():
            routes["book?token_id=%s" % token_id] = (200, body(book))
        http = HttpClient(transport=FakeTransport(routes))
        payload = negrisk.scan(http, limit=10)
        dist = payload["group_distribution"]
        self.assertEqual(dist["by_state"],
                         {"open": 0, "closed": 1, "unknown": 0})
        self.assertEqual(dist["open"] + dist["closed"]
                         + dist["unknown"], payload["groups_found"])
        self.assertEqual(dist["complete_false"], 0)
        self.assertEqual(dist["fee_known_false"], 0)


class ScanRegressionV5Test(unittest.TestCase):
    """R1-R4: offline regressions, all through negrisk.scan.

    Each case builds a group whose fee-adjusted Yes sum is 0.95
    (below the 0.98 threshold) when every leg is counted, so any
    misclassification shows up directly as a false alert. Only the
    transport layer is faked; grouping, state and fee logic are
    the real code. Every test in this class except the explicit
    event-field guard fails on the previous release's code.
    """

    def _scan(self, legs, event, books):
        routes = {"gamma-api.polymarket.com/events": (200, body([event]))}
        for token_id, book in books.items():
            routes["book?token_id=%s" % token_id] = (200, body(book))
        http = HttpClient(transport=FakeTransport(routes))
        return negrisk.scan(http, limit=10)

    def _event(self, legs, **overrides):
        event = {"id": "e1", "slug": "evt", "negRiskAugmented": False,
                 "markets": legs}
        event.update(overrides)
        return event

    def _books3(self):
        return books_for([(1, 0.40, 500), (2, 0.30, 40), (3, 0.25, 900)])

    def test_r1_scan_leg_missing_group_id_marks_group_incomplete(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        del legs[2]["negRiskMarketID"]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40)])
        payload = self._scan(legs, self._event(legs), books)
        self.assertEqual(payload["groups_found"], 1)
        group = payload["groups"][0]
        self.assertEqual(group["expected_legs"], 3)
        self.assertEqual(group["actual_legs"], 2)
        self.assertFalse(group["complete"])
        self.assertTrue(any(r.startswith("leg_count_mismatch")
                            for r in group["incomplete_reasons"]))
        self.assertTrue(any(r.startswith("unattributed_market")
                            for r in group["incomplete_reasons"]))
        self.assertFalse(group["alert"])
        self.assertEqual(payload["alerts"], 0)

    def test_r1_scan_leg_missing_negrisk_flag_marks_group_incomplete(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        legs[2]["negRisk"] = False
        books = books_for([(1, 0.40, 500), (2, 0.30, 40)])
        payload = self._scan(legs, self._event(legs), books)
        group = payload["groups"][0]
        self.assertEqual(group["expected_legs"], 3)
        self.assertEqual(group["actual_legs"], 2)
        self.assertFalse(group["complete"])
        self.assertTrue(any(r.startswith("market_not_in_group")
                            for r in group["incomplete_reasons"]))
        self.assertFalse(group["alert"])

    def test_r1_scan_multi_group_event_unattributed_market(self):
        legs = [leg(1, 0.40, gid="0xA"), leg(2, 0.30, gid="0xA"),
                leg(3, 0.40, gid="0xB"), leg(4, 0.30, gid="0xB")]
        stray = leg(9, 0.10)
        del stray["negRisk"]
        del stray["negRiskMarketID"]
        markets = legs + [stray]
        books = books_for([(1, 0.40, 500), (2, 0.30, 40),
                           (3, 0.40, 500), (4, 0.30, 40)])
        payload = self._scan(markets, self._event(markets), books)
        self.assertEqual(payload["groups_found"], 2)
        for group in payload["groups"]:
            self.assertFalse(group["complete"], group["group_id"])
            self.assertTrue(
                any(r.startswith("unattributed_market")
                    for r in group["incomplete_reasons"]),
                group["group_id"])
            self.assertFalse(group["alert"], group["group_id"])
        self.assertEqual(payload["alerts"], 0)

    def test_r2_scan_augmented_flag_absent_everywhere_is_unknown(self):
        for variant in ("missing", "none"):
            legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
            event = self._event(legs)
            if variant == "missing":
                for entry in legs:
                    del entry["negRiskAugmented"]
                del event["negRiskAugmented"]
            else:
                for entry in legs:
                    entry["negRiskAugmented"] = None
                event["negRiskAugmented"] = None
            payload = self._scan(legs, event, self._books3())
            group = payload["groups"][0]
            self.assertEqual(group["group_state"], "unknown", variant)
            self.assertFalse(group["alert"], variant)
            self.assertEqual(payload["alerts"], 0, variant)

    def test_r3_scan_leg_missing_accepting_orders_is_unknown(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        del legs[2]["acceptingOrders"]
        payload = self._scan(legs, self._event(legs), self._books3())
        group = payload["groups"][0]
        self.assertEqual(group["group_state"], "unknown")
        self.assertFalse(group["complete"])
        self.assertTrue(any(r.startswith("state_field_missing")
                            and "acceptingOrders" in r
                            for r in group["incomplete_reasons"]))
        self.assertFalse(group["alert"])

    def test_r3_scan_closed_leg_with_none_accepting_orders_is_unknown(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        legs[2]["closed"] = True
        legs[2]["acceptingOrders"] = None
        payload = self._scan(legs, self._event(legs), self._books3())
        group = payload["groups"][0]
        self.assertEqual(group["group_state"], "unknown")
        self.assertTrue(any(r.startswith("state_field_")
                            for r in group["incomplete_reasons"]))
        self.assertFalse(group["alert"])

    def test_r3_scan_event_without_accepting_orders_still_closed(self):
        # Guard: the event object is only checked for the fields it
        # actually carries; a missing event-level acceptingOrders
        # must not condemn an otherwise fully stated group.
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        event = self._event(legs, closed=False, active=True)
        payload = self._scan(legs, event, self._books3())
        group = payload["groups"][0]
        self.assertEqual(group["group_state"], "closed")
        self.assertTrue(group["alert"])

    def test_r4_scan_leg_without_yes_outcome_is_incomplete(self):
        legs = [leg(1, 0.40), leg(2, 0.30), leg(3, 0.25)]
        legs[0]["outcomes"] = "[\"No\", \"Maybe\"]"
        legs[0]["clobTokenIds"] = "[\"tokX\", \"tokY\"]"
        books = self._books3()
        books["tokX"] = clob_book(0.40, 500)
        payload = self._scan(legs, self._event(legs), books)
        group = payload["groups"][0]
        self.assertFalse(group["complete"])
        self.assertTrue(any(r.startswith("yes_outcome_missing")
                            for r in group["incomplete_reasons"]))
        self.assertEqual(group["sum_best_ask"], 0.55)
        self.assertFalse(group["alert"])
        self.assertEqual(payload["alerts"], 0)


def build(bids, asks, **kwargs):
    return schema.build_record("polymarket", "1", "s", "t", "Yes", "111",
                               bids, asks, "src", **kwargs)


def lvl(price, size):
    return {"price": price, "size": size}


class BookBoundaryTest(unittest.TestCase):
    """Non-finite numbers, malformed sides and size-0 levels."""

    GOOD_BIDS = [lvl("0.40", "10")]
    GOOD_ASKS = [lvl("0.45", "10")]

    def test_unreadable_levels_are_dropped_and_flagged(self):
        bad_levels = [lvl("NaN", "5"), lvl("0.44", "nan"),
                      lvl("Infinity", "5"), lvl("0.44", "inf"),
                      lvl("-inf", "5"), lvl("0.44", "-1"), lvl("1.5", "5"),
                      lvl("-0.1", "5"), lvl("abc", "5"), lvl(None, "5"),
                      lvl("0.44", 10 ** 400), {"price": "0.44"}, None, "x"]
        for bad in bad_levels:
            with self.subTest(level=str(bad)[:40]):
                rec = build(self.GOOD_BIDS, [bad] + self.GOOD_ASKS)
                self.assertEqual(rec["best_ask"], 0.45)
                self.assertEqual(rec["best_ask_size"], 10.0)
                self.assertEqual(rec["quality_flags"], ["MALFORMED_BOOK"])
                self.assertEqual(schema.classify_bucket(rec), "malformed")
                json.dumps(rec, allow_nan=False)

    def test_size_zero_level_is_not_a_quote(self):
        rec = build(self.GOOD_BIDS, [lvl("0.30", "0")] + self.GOOD_ASKS)
        self.assertEqual(rec["best_ask"], 0.45)
        self.assertEqual(len(rec["asks"]), 1)
        self.assertEqual(rec["quality_flags"], [])

    def test_only_size_zero_levels_is_an_empty_side(self):
        rec = build(self.GOOD_BIDS, [lvl("0.45", "0")])
        self.assertEqual(rec["quality_flags"], ["SINGLE_SIDED"])
        rec = build([lvl("0.5", 0)], [lvl("0.5", 0)])
        self.assertEqual(rec["quality_flags"], ["EMPTY_BOOK"])

    def test_real_crossed_book_is_still_flagged(self):
        rec = build([lvl("0.50", "1")], self.GOOD_ASKS)
        self.assertEqual(rec["quality_flags"], ["CROSSED_BOOK"])

    def test_side_that_is_not_a_list_is_malformed_not_empty(self):
        for side in (None, "oops", 5, {}):
            with self.subTest(side=side):
                both = build(side, side, placeholder_hint=True)
                self.assertEqual(both["quality_flags"], ["MALFORMED_BOOK"])
                one = build(side, self.GOOD_ASKS)
                self.assertEqual(one["quality_flags"], ["MALFORMED_BOOK"])
                self.assertEqual(one["best_ask"], 0.45)

    def test_malformed_side_next_to_an_empty_side(self):
        for bids, asks in ((None, []), ([], None)):
            rec = build(bids, asks)
            self.assertEqual(rec["quality_flags"], ["MALFORMED_BOOK"])

    def test_malformed_book_through_both_adapters(self):
        bad = {"bids": None, "asks": "oops"}
        records = polymarket.snapshot(
            gamma_http([GAMMA_MARKET], {"111": bad, "222": bad}), limit=5)
        records += limitless.snapshot(
            limitless_http([LX_REAL], {"real-mkt": bad}), limit=5)
        records += limitless.snapshot(
            limitless_http([LX_REAL], {"real-mkt": {"bids": None,
                                                    "asks": None}}), limit=5)
        self.assertEqual(len(records), 4)
        for rec in records:
            self.assertEqual(rec["quality_flags"], ["MALFORMED_BOOK"])
        self.assertEqual(schema.bucket_counts(records)["malformed"], 4)

    def test_negrisk_ignores_unusable_asks(self):
        for asks in (None, 5, "oops", {}, [None], [lvl("NaN", "5")],
                     [lvl("0.4", "0")], [lvl("0.4", 10 ** 400)]):
            with self.subTest(asks=str(asks)[:40]):
                self.assertIsNone(negrisk.best_ask_level({"asks": asks}))
        for value in ("NaN", float("inf"), 0, 1):
            self.assertIsNone(negrisk.leg_best_ask_gamma({"bestAsk": value}))


class SourceMetadataTest(unittest.TestCase):
    def _record(self, **extra):
        book = dict(CLOB_BOOK, **extra)
        return polymarket.normalize_market(
            GAMMA_MARKET, {"111": book, "222": None})

    def test_venue_time_and_hash_are_kept(self):
        rec, failed = self._record(timestamp="1767225600123", hash="abc")
        self.assertEqual(rec["source_timestamp"],
                         "2026-01-01T00:00:00.123000+00:00")
        self.assertEqual(rec["source_hash"], "abc")
        self.assertIsNone(failed["source_timestamp"])
        self.assertIsNone(failed["source_hash"])

    def test_unusable_venue_time_is_none(self):
        for value in (None, "", "soon", "-5", True, 1.5, 10 ** 30):
            with self.subTest(value=value):
                rec = self._record(timestamp=value)[0]
                self.assertIsNone(rec["source_timestamp"])


class RetryTest(unittest.TestCase):
    def _get(self, *responses):
        """Return (result or NormalizeError, number of calls, waits)."""
        queue = list(responses)
        calls, waits = [], []

        def transport(url, timeout):
            calls.append(url)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        client = HttpClient(transport=transport, sleep=waits.append)
        try:
            result = client.get_json("u")
        except NormalizeError as exc:
            result = exc
        self.assertEqual(queue, [])
        return result, len(calls), waits

    OK = (200, b"{}")

    def test_transient_failures_are_retried(self):
        network = NormalizeError("down", error_type="network_error")
        for failure in ((429, b""), (500, b""), (503, b""), network):
            with self.subTest(failure=str(failure)):
                self.assertEqual(self._get(failure, self.OK),
                                 ({}, 2, [1.0]))

    def test_gives_up_after_three_attempts(self):
        result, _, waits = self._get(*[(429, b"")] * 3)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(waits, [1.0, 4.0])
        down = NormalizeError("down", error_type="network_error")
        result, _, waits = self._get(down, down, down)
        self.assertEqual(result.error_type, "network_error")
        self.assertEqual(waits, [1.0, 4.0])

    def test_final_answers_are_not_retried(self):
        for response in ((404, b""), (400, b""), (200, b"not json")):
            with self.subTest(response=response):
                self.assertEqual(self._get(response)[1], 1)

    def test_retry_after_is_respected(self):
        def limited(value):
            return 429, b"", {"Retry-After": value}
        self.assertEqual(self._get(limited("7"), self.OK)[2], [7.0])
        self.assertEqual(self._get(limited("0"), self.OK)[2], [1.0])
        self.assertEqual(self._get(limited("soon"), self.OK)[2], [1.0])
        # Longer than we are willing to wait: stop instead of asking early.
        result, calls, waits = self._get(limited("3600"))
        self.assertEqual((result.status_code, calls, waits), (429, 1, []))

    def test_connection_cut_mid_body_is_a_network_error(self):
        broken = mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = \
            http.client.IncompleteRead(b"{")
        with mock.patch.object(urllib.request, "urlopen",
                               return_value=broken):
            with self.assertRaises(NormalizeError) as ctx:
                HttpClient(sleep=lambda s: None).get_json("http://x/")
        self.assertEqual(ctx.exception.error_type, "network_error")

    def test_nan_literal_is_not_valid_json(self):
        result = self._get((200, b'{"price": NaN}'))[0]
        self.assertEqual(result.error_type, "malformed_json")


class EventPagingTest(unittest.TestCase):
    def _fetch(self, pages, limit, page_size=2):
        urls = []

        def transport(url, timeout):
            urls.append(url)
            return 200, body(pages[len(urls) - 1])

        client = polymarket.PolymarketClient(HttpClient(transport=transport))
        return client.fetch_events(limit=limit, page_size=page_size), urls

    def test_event_repeated_by_page_drift_is_kept_once(self):
        a, b, c, d = ({"id": i} for i in "abcd")
        events, urls = self._fetch([[a, b], [b, c], [d]], limit=10)
        self.assertEqual(events, [a, b, c, d])
        self.assertEqual(len(urls), 3)

    def test_result_never_exceeds_the_limit(self):
        a, b, c, d = ({"id": i} for i in "abcd")
        events, _ = self._fetch([[a, b], [c, d]], limit=3)
        self.assertEqual(events, [a, b, c])

    def test_repeating_page_fails_instead_of_looping(self):
        page = [{"id": "a"}, {"id": "b"}]
        with self.assertRaises(NormalizeError) as ctx:
            self._fetch([page, page], limit=10)
        self.assertEqual(ctx.exception.error_type, "no_progress")

    def test_more_than_one_page_of_markets_is_fetched(self):
        # Gamma silently returns 100 markets however many are asked for.
        markets = [{"id": str(i)} for i in range(250)]
        urls = []

        def transport(url, timeout):
            urls.append(url)
            offset = int(url.split("offset=")[1].split("&")[0])
            return 200, body(markets[offset:offset + 100])

        client = polymarket.PolymarketClient(HttpClient(transport=transport))
        self.assertEqual(client.fetch_markets(limit=230, neg_risk_only=True),
                         markets[:230])
        self.assertEqual(len(urls), 3)
        self.assertTrue(all("limit=100&" in u and "neg_risk=true" in u
                            for u in urls))

    def test_entries_without_id_are_never_merged(self):
        events, _ = self._fetch([[{}, {}], [{}]], limit=10)
        self.assertEqual(len(events), 3)


class JsonOutputTest(unittest.TestCase):
    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_nan_is_refused_with_nothing_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.json")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write('{"a": 1, "b": NaN}')
            self.assertEqual(self._run("json", "--in", src), (2, ""))
            with self.assertRaises(ValueError):
                cli._emit({"b": float("nan")}, os.path.join(tmp, "o.json"))
            self.assertEqual(os.listdir(tmp), ["in.json"])

    def test_one_overflowing_reference_price_does_not_lose_the_snapshot(self):
        # 1e999 is valid JSON text that Python reads as infinity.
        raw = body([GAMMA_MARKET]).replace(b"0.41", b"1e999")
        client = HttpClient(transport=FakeTransport({
            "gamma-api": (200, raw), "book?": (200, body(CLOB_BOOK))}))
        with mock.patch.object(cli, "HttpClient", return_value=client):
            code, text = self._run("snapshot", "--platform", "polymarket")
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(text)["records"][0]["gamma_best_ask"])


if __name__ == "__main__":
    unittest.main()
