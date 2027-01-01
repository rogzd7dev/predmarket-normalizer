"""Unified L2 order book schema shared by all platform adapters.

A normalized record is a plain dict with these fields:

  platform       "polymarket" or "limitless"
  market_id      platform-native market identifier (string)
  slug           platform-native slug
  title          human readable market title
  outcome        outcome label this book belongs to (for example "Yes")
  token_id       platform-native token identifier for the outcome
  timestamp      ISO-8601 UTC fetch time
  bids           list of {"price": float, "size": float}, best first
  asks           list of {"price": float, "size": float}, best first
  best_bid       highest bid price or None
  best_ask       lowest ask price or None
  mid            (best_bid + best_ask) / 2 or None
  spread         best_ask - best_bid or None
  best_bid_size  size available at best_bid or None
  best_ask_size  size available at best_ask or None
  quality_flags  list of data-quality labels (see README.md)
  source         URL the book was fetched from

Adapter-specific extra fields:

  fetch_status_code    (limitless) HTTP status of the book fetch:
                       200 on success, the failing status code on an
                       HTTP failure, or None when no request was made
                       or the failure carried no status
  fetch_error_type     (limitless) structured error category of the
                       book fetch, or None on success
  collateral_decimals  (limitless) decimals of the market collateral
                       token; sizes are converted from fixed-point raw
                       units into whole collateral units with it
  group_slug           (limitless) slug of the parent group container,
                       present on records expanded from a container
  group_title          (limitless) title of the parent group container
  source_timestamp     (polymarket) the venue's own time for the book
                       as ISO-8601 UTC, or None when not given
  source_hash          (polymarket) the venue's own hash of the book,
                       or None when not given
  gamma_best_bid       (polymarket) Gamma's own best bid indication,
                       reference only, never used for deviation math
  gamma_best_ask       (polymarket) Gamma's own best ask indication,
                       reference only, never used for deviation math

Quality flags:
  EMPTY_BOOK         no bids and no asks at all
  SINGLE_SIDED       only one side of the book is present
  PLACEHOLDER_PRICE  every price indication sits at exactly 0.5 while
                     the book carries no real depth (a venue stub price)
  CROSSED_BOOK       best_bid is greater than best_ask
  BOOK_FETCH_FAILED  the per-market book request failed; levels are empty
  AMM_MARKET         the venue trades this market through an automated
                     market maker, so it has no order book by design;
                     the flag marks that case separately instead of
                     counting it as a failed book fetch
  MALFORMED_BOOK     the book was fetched but part of it is unreadable:
                     a side is missing or not a list, or a level has a
                     price or size that is not a finite number in range.
                     Unreadable levels are dropped, and a side lost this
                     way is never reported as empty

Levels with size 0 carry no order. They are dropped without a flag.

Mutually exclusive quality buckets (see classify_bucket):
  Every record lands in exactly one bucket. Priority order:
    1. fetch_failed       BOOK_FETCH_FAILED is present
    2. amm                AMM_MARKET is present (an AMM market has no
                          order book by design, so it is counted in
                          its own bucket, never as an empty book)
    3. malformed          MALFORMED_BOOK is present
    4. empty_placeholder  EMPTY_BOOK or PLACEHOLDER_PRICE is present
    5. single_sided       SINGLE_SIDED is present
    6. two_sided          none of the above: both sides of the book
                          carry a quote. This says nothing about how
                          good the liquidity is; it only records that
                          quotes exist on both sides.
  The six bucket counts always sum to the total record count. Bucket
  counts are reported alongside (not instead of) the per-flag counts,
  which are not mutually exclusive.
"""

import math
from datetime import datetime, timezone

FLAG_EMPTY_BOOK = "EMPTY_BOOK"
FLAG_SINGLE_SIDED = "SINGLE_SIDED"
FLAG_PLACEHOLDER_PRICE = "PLACEHOLDER_PRICE"
FLAG_CROSSED_BOOK = "CROSSED_BOOK"
FLAG_BOOK_FETCH_FAILED = "BOOK_FETCH_FAILED"
FLAG_AMM_MARKET = "AMM_MARKET"
FLAG_MALFORMED_BOOK = "MALFORMED_BOOK"

BUCKET_TWO_SIDED = "two_sided"
BUCKET_CLEAN = BUCKET_TWO_SIDED  # backwards-compatible alias
BUCKET_SINGLE_SIDED = "single_sided"
BUCKET_EMPTY_PLACEHOLDER = "empty_placeholder"
BUCKET_FETCH_FAILED = "fetch_failed"
BUCKET_AMM = "amm"
BUCKET_MALFORMED = "malformed"
ALL_BUCKETS = (BUCKET_TWO_SIDED, BUCKET_SINGLE_SIDED,
               BUCKET_EMPTY_PLACEHOLDER, BUCKET_FETCH_FAILED,
               BUCKET_AMM, BUCKET_MALFORMED)


def classify_bucket(record):
    """Return the one mutually exclusive quality bucket for a record.

    Priority order (first match wins, so buckets never overlap):
      1. fetch_failed       BOOK_FETCH_FAILED is present
      2. amm                AMM_MARKET is present
      3. malformed          MALFORMED_BOOK is present
      4. empty_placeholder  EMPTY_BOOK or PLACEHOLDER_PRICE is present
      5. single_sided       SINGLE_SIDED is present
      6. two_sided          none of the above
    """
    flags = set(record.get("quality_flags") or [])
    if FLAG_BOOK_FETCH_FAILED in flags:
        return BUCKET_FETCH_FAILED
    if FLAG_AMM_MARKET in flags:
        return BUCKET_AMM
    if FLAG_MALFORMED_BOOK in flags:
        return BUCKET_MALFORMED
    if FLAG_EMPTY_BOOK in flags or FLAG_PLACEHOLDER_PRICE in flags:
        return BUCKET_EMPTY_PLACEHOLDER
    if FLAG_SINGLE_SIDED in flags:
        return BUCKET_SINGLE_SIDED
    return BUCKET_TWO_SIDED


def bucket_counts(records):
    """Count records per mutually exclusive bucket.

    The six counts always sum to len(records).
    """
    counts = {name: 0 for name in ALL_BUCKETS}
    for record in records:
        counts[classify_bucket(record)] += 1
    return counts


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def epoch_ms_to_iso(value):
    """Epoch milliseconds (int or digit string) as ISO-8601 UTC, or None."""
    if isinstance(value, bool) or not str(value).isdecimal():
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000,
                                      timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def finite_or_none(value):
    """value unchanged, or None when it is a NaN or infinite float."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _clean_levels(levels):
    """Return (valid levels, malformed) for one raw side of a book.

    malformed is True when the side is not a list or when any level had
    to be dropped as unreadable. Size 0 and prices of exactly 0 or 1 are
    readable but are not quotes; they are dropped without marking the
    side. Sorting is left to the caller.
    """
    if not isinstance(levels, (list, tuple)):
        return [], True
    cleaned = []
    malformed = False
    for lvl in levels:
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, TypeError, ValueError, OverflowError):
            malformed = True
            continue
        # NaN fails both comparisons, so it is caught here too.
        if not (0 <= price <= 1 and 0 <= size < math.inf):
            malformed = True
            continue
        if 0 < price < 1 and size > 0:
            cleaned.append({"price": price, "size": size})
    return cleaned, malformed


def build_record(platform, market_id, slug, title, outcome, token_id,
                 raw_bids, raw_asks, source, extra_flags=None,
                 placeholder_hint=False, timestamp=None):
    """Assemble one normalized record from raw venue levels."""
    bids, bids_malformed = _clean_levels(raw_bids)
    asks, asks_malformed = _clean_levels(raw_asks)
    bids.sort(key=lambda x: -x["price"])
    asks.sort(key=lambda x: x["price"])

    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None
    best_bid_size = bids[0]["size"] if bids else None
    best_ask_size = asks[0]["size"] if asks else None
    mid = None
    spread = None
    if best_bid is not None and best_ask is not None:
        mid = (best_bid + best_ask) / 2.0
        spread = best_ask - best_bid

    flags = list(extra_flags or [])
    if bids_malformed or asks_malformed:
        flags.append(FLAG_MALFORMED_BOOK)
    # A side lost to unreadable data is unknown, not empty.
    bids_empty = not bids and not bids_malformed
    asks_empty = not asks and not asks_malformed
    if bids_empty and asks_empty:
        flags.append(FLAG_EMPTY_BOOK)
    elif (bids_empty and asks) or (asks_empty and bids):
        flags.append(FLAG_SINGLE_SIDED)
    if best_bid is not None and best_ask is not None and best_bid > best_ask:
        flags.append(FLAG_CROSSED_BOOK)
    # A venue stub price: indications pinned at exactly 0.5 with no real
    # depth behind them. Limitless serves prices [0.5, 0.5] for markets
    # whose book is empty; treat that combination as a placeholder.
    if placeholder_hint and bids_empty and asks_empty:
        flags.append(FLAG_PLACEHOLDER_PRICE)

    return {
        "platform": platform,
        "market_id": str(market_id),
        "slug": slug,
        "title": title,
        "outcome": outcome,
        "token_id": str(token_id) if token_id is not None else None,
        "timestamp": timestamp or utc_now_iso(),
        "bids": bids,
        "asks": asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread": spread,
        "best_bid_size": best_bid_size,
        "best_ask_size": best_ask_size,
        "quality_flags": sorted(set(flags)),
        "source": source,
    }
