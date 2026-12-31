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

Mutually exclusive quality buckets (see classify_bucket):
  Every record lands in exactly one bucket. Priority order:
    1. fetch_failed       BOOK_FETCH_FAILED is present
    2. amm                AMM_MARKET is present (an AMM market has no
                          order book by design, so it is counted in
                          its own bucket, never as an empty book)
    3. empty_placeholder  EMPTY_BOOK or PLACEHOLDER_PRICE is present
    4. single_sided       SINGLE_SIDED is present
    5. two_sided          none of the above: both sides of the book
                          carry a quote. This says nothing about how
                          good the liquidity is; it only records that
                          quotes exist on both sides.
  The five bucket counts always sum to the total record count. Bucket
  counts are reported alongside (not instead of) the per-flag counts,
  which are not mutually exclusive.
"""

from datetime import datetime, timezone

FLAG_EMPTY_BOOK = "EMPTY_BOOK"
FLAG_SINGLE_SIDED = "SINGLE_SIDED"
FLAG_PLACEHOLDER_PRICE = "PLACEHOLDER_PRICE"
FLAG_CROSSED_BOOK = "CROSSED_BOOK"
FLAG_BOOK_FETCH_FAILED = "BOOK_FETCH_FAILED"
FLAG_AMM_MARKET = "AMM_MARKET"

BUCKET_TWO_SIDED = "two_sided"
BUCKET_CLEAN = BUCKET_TWO_SIDED  # backwards-compatible alias
BUCKET_SINGLE_SIDED = "single_sided"
BUCKET_EMPTY_PLACEHOLDER = "empty_placeholder"
BUCKET_FETCH_FAILED = "fetch_failed"
BUCKET_AMM = "amm"
ALL_BUCKETS = (BUCKET_TWO_SIDED, BUCKET_SINGLE_SIDED,
               BUCKET_EMPTY_PLACEHOLDER, BUCKET_FETCH_FAILED,
               BUCKET_AMM)


def classify_bucket(record):
    """Return the one mutually exclusive quality bucket for a record.

    Priority order (first match wins, so buckets never overlap):
      1. fetch_failed       BOOK_FETCH_FAILED is present
      2. amm                AMM_MARKET is present
      3. empty_placeholder  EMPTY_BOOK or PLACEHOLDER_PRICE is present
      4. single_sided       SINGLE_SIDED is present
      5. two_sided          none of the above
    """
    flags = set(record.get("quality_flags") or [])
    if FLAG_BOOK_FETCH_FAILED in flags:
        return BUCKET_FETCH_FAILED
    if FLAG_AMM_MARKET in flags:
        return BUCKET_AMM
    if FLAG_EMPTY_BOOK in flags or FLAG_PLACEHOLDER_PRICE in flags:
        return BUCKET_EMPTY_PLACEHOLDER
    if FLAG_SINGLE_SIDED in flags:
        return BUCKET_SINGLE_SIDED
    return BUCKET_TWO_SIDED


def bucket_counts(records):
    """Count records per mutually exclusive bucket.

    The five counts always sum to len(records).
    """
    counts = {name: 0 for name in ALL_BUCKETS}
    for record in records:
        counts[classify_bucket(record)] += 1
    return counts


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def _clean_levels(levels):
    """Validate and sort raw levels. Bids best-first, asks best-first
    is decided by the caller through the sort key."""
    cleaned = []
    for lvl in levels or []:
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0 or price >= 1 or size < 0:
            continue
        cleaned.append({"price": price, "size": size})
    return cleaned


def build_record(platform, market_id, slug, title, outcome, token_id,
                 raw_bids, raw_asks, source, extra_flags=None,
                 placeholder_hint=False, timestamp=None):
    """Assemble one normalized record from raw venue levels."""
    bids = sorted(_clean_levels(raw_bids), key=lambda x: -x["price"])
    asks = sorted(_clean_levels(raw_asks), key=lambda x: x["price"])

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
    if not bids and not asks:
        flags.append(FLAG_EMPTY_BOOK)
    elif not bids or not asks:
        flags.append(FLAG_SINGLE_SIDED)
    if best_bid is not None and best_ask is not None and best_bid > best_ask:
        flags.append(FLAG_CROSSED_BOOK)
    # A venue stub price: indications pinned at exactly 0.5 with no real
    # depth behind them. Limitless serves prices [0.5, 0.5] for markets
    # whose book is empty; treat that combination as a placeholder.
    depth = sum(l["size"] for l in bids) + sum(l["size"] for l in asks)
    if placeholder_hint and depth == 0:
        flags.append(FLAG_PLACEHOLDER_PRICE)
    elif (best_bid == 0.5 and best_ask == 0.5 and depth == 0):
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
