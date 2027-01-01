"""Polymarket adapter: Gamma market metadata plus CLOB L2 books.

Read-only public endpoints:
  Gamma: https://gamma-api.polymarket.com/markets
  Gamma: https://gamma-api.polymarket.com/events
  CLOB:  https://clob.polymarket.com/book?token_id=<id>
"""

import json

from .errors import NormalizeError
from .schema import (FLAG_BOOK_FETCH_FAILED, build_record, epoch_ms_to_iso,
                     finite_or_none)

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

# Gamma /events rejects oversized pages (HTTP 406 probed 2026-12-31 for
# limit=100); 50 is the largest verified page size.
EVENTS_PAGE_SIZE = 50
# Gamma /markets silently cuts larger pages to 100 (probed 2027-01-01 with
# limit=300), so more than 100 markets need paging.
MARKETS_PAGE_SIZE = 100


class PolymarketClient:
    def __init__(self, http):
        self._http = http

    def _fetch_pages(self, path, limit, page_size, extra=""):
        """Page through a Gamma list endpoint, up to limit entries.

        The list can shift while it is being paged, which repeats
        entries across pages. Entries are deduplicated by id (first
        occurrence wins). A full page with nothing new before the limit
        is reached raises NormalizeError (error_type "no_progress").
        """
        entries = []
        seen_ids = set()
        offset = 0
        limit = int(limit)
        page_limit = min(int(page_size), limit)
        while len(entries) < limit:
            url = ("%s/%s?limit=%d&offset=%d&active=true&closed=false%s"
                   % (GAMMA_BASE, path, page_limit, offset, extra))
            data = self._http.get_json(url)
            if not isinstance(data, list):
                raise NormalizeError("gamma %s payload is not a list" % path,
                                     error_type="malformed_payload")
            before = len(entries)
            for entry in data:
                entry_id = entry.get("id") if isinstance(entry, dict) \
                    else None
                if entry_id is not None:
                    if str(entry_id) in seen_ids:
                        continue
                    seen_ids.add(str(entry_id))
                entries.append(entry)
            if len(data) < page_limit:
                break
            if len(entries) == before:
                raise NormalizeError(
                    "gamma %s page at offset %d added nothing new before "
                    "the limit of %d was reached" % (path, offset, limit),
                    error_type="no_progress")
            offset += len(data)
        return entries[:limit]

    def fetch_markets(self, limit=100, neg_risk_only=False,
                      page_size=MARKETS_PAGE_SIZE):
        """Page through Gamma /markets and return up to limit markets."""
        return self._fetch_pages(
            "markets", limit, page_size,
            extra="&neg_risk=true" if neg_risk_only else "")

    def fetch_events(self, limit=500, page_size=EVENTS_PAGE_SIZE):
        """Page through Gamma /events and return up to limit events.

        Each event object carries its full markets list (the complete
        leg set of any NegRisk group it hosts) plus the event-level
        negRiskAugmented flag, so paging events can never truncate a
        group the way a single /markets page could.
        """
        return self._fetch_pages("events", limit, page_size)

    def fetch_book(self, token_id):
        url = "%s/book?token_id=%s" % (CLOB_BASE, token_id)
        data = self._http.get_json(url)
        if not isinstance(data, dict) or "bids" not in data or "asks" not in data:
            raise NormalizeError("clob book payload malformed for token %s"
                                 % token_id,
                                 error_type="malformed_payload")
        return data


def parse_token_ids(market):
    """Gamma ships clobTokenIds as a JSON-encoded string."""
    raw = market.get("clobTokenIds")
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(t) for t in raw]
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise NormalizeError("clobTokenIds not parseable for market %s"
                             % market.get("id"),
                             error_type="malformed_payload") from exc
    if not isinstance(parsed, list):
        raise NormalizeError("clobTokenIds is not a list for market %s"
                             % market.get("id"),
                             error_type="malformed_payload")
    return [str(t) for t in parsed]


def parse_outcomes(market):
    raw = market.get("outcomes")
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(o) for o in raw]
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(o) for o in parsed] if isinstance(parsed, list) else []


def normalize_market(market, books_by_token):
    """Build one record per outcome token of a Gamma market.

    books_by_token maps token_id -> raw CLOB book dict. A token with no
    fetched book yields an empty record flagged BOOK_FETCH_FAILED when a
    fetch was attempted and failed (marked by a None entry), or a plain
    empty record when no fetch was requested.
    """
    if not isinstance(market, dict) or "id" not in market:
        raise NormalizeError("gamma market entry malformed",
                             error_type="malformed_payload")
    tokens = parse_token_ids(market)
    outcomes = parse_outcomes(market)
    records = []
    for idx, token_id in enumerate(tokens):
        outcome = outcomes[idx] if idx < len(outcomes) else "outcome-%d" % idx
        book = books_by_token.get(token_id)
        attempted = token_id in books_by_token
        extra = []
        if attempted and book is None:
            extra.append(FLAG_BOOK_FETCH_FAILED)
        raw_bids = book.get("bids") if book else []
        raw_asks = book.get("asks") if book else []
        record = build_record(
            platform="polymarket",
            market_id=market.get("id"),
            slug=market.get("slug"),
            title=market.get("question"),
            outcome=outcome,
            token_id=token_id,
            raw_bids=raw_bids,
            raw_asks=raw_asks,
            source="%s/book?token_id=%s" % (CLOB_BASE, token_id),
            extra_flags=extra,
        )
        # Gamma's own top-of-book indications ride along as reference
        # fields only. They are never used for deviation math: the
        # NegRisk monitor reads best ask and depth from the CLOB book
        # itself, because the two sources can disagree.
        record["gamma_best_bid"] = finite_or_none(market.get("bestBid"))
        record["gamma_best_ask"] = finite_or_none(market.get("bestAsk"))
        # The venue's own time and hash of the book. `timestamp` is only
        # the local fetch time and cannot show that a book is old.
        record["source_timestamp"] = epoch_ms_to_iso(
            book.get("timestamp") if book else None)
        record["source_hash"] = book.get("hash") if book else None
        records.append(record)
    return records


def snapshot(http, limit=10):
    """Fetch Gamma markets and their CLOB books; return records."""
    client = PolymarketClient(http)
    markets = client.fetch_markets(limit=limit)
    records = []
    for market in markets:
        books = {}
        for token_id in parse_token_ids(market):
            try:
                books[token_id] = client.fetch_book(token_id)
            except NormalizeError:
                books[token_id] = None
        records.extend(normalize_market(market, books))
    return records
