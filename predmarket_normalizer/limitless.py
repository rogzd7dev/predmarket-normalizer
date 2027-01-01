"""Limitless adapter: active markets list plus per-market order book.

Read-only public endpoints:
  https://api.limitless.exchange/markets/active?limit=<n>
  https://api.limitless.exchange/markets/<slug>/orderbook

Pagination: the venue caps one page at 25 entries, so the adapter
always requests pages of exactly 25 and walks the `page` parameter.
Entries are deduplicated by slug as they arrive (first occurrence
wins) and the collected list is truncated to the requested limit at
the end. A page that adds no new entry before the limit is reached
fails the whole fetch with a "no_progress" NormalizeError: the
adapter never loops forever and never silently returns a truncated
list.

Status gating: only markets the venue reports as funded and live are
book-fetched. A market is fetched only when its `status` field is
exactly "FUNDED" and its `expired` field is not True. Markets with
any other status are counted as skipped, and markets whose payload
carries no `status` at all are counted separately as unknown-status
skips. Skipped markets produce no records and never count as failed
fetches.

Group containers: some entries in the active list are parent
containers (marketType "group", carrying a nested `markets` list of
child markets). A container has no order book of its own, so it is
expanded into its child markets and every child book is fetched by
the child's own slug. Each child record keeps the container context:
the child inherits the container's tradeType when it does not carry
one of its own, and the record is stamped with group_slug and
group_title. A container whose child list is empty or missing is
counted as skipped_empty_group and contributes no records; a list
entry that is not a JSON object at all is counted as malformed.

AMM markets: entries whose `tradeType` is "amm" trade through an
automated market maker and have no order book by design. They are
not fetched; their records carry the AMM_MARKET flag instead of
BOOK_FETCH_FAILED.

Sizes: the venue returns order book sizes as fixed-point integers in
the market's collateral token base units. Sizes are converted to
whole collateral units with exact Decimal arithmetic using
collateralToken.decimals (default 6 when the payload does not carry
it). Prices are decimal fractions and pass through unchanged.

Failure context: every record carries fetch_status_code and
fetch_error_type. A successful fetch reports 200 and None; a failed
fetch reports the structured status code and error type of the
NormalizeError that the fetch raised. One market's failure never
aborts the batch: the record is kept, flagged BOOK_FETCH_FAILED,
and the snapshot continues with the next market.
"""

from decimal import Decimal, InvalidOperation

from .errors import NormalizeError
from .schema import FLAG_AMM_MARKET, FLAG_BOOK_FETCH_FAILED, build_record

API_BASE = "https://api.limitless.exchange"

# The venue caps one markets page at 25 entries; the page size is
# fixed so every request is identical in shape.
PAGE_SIZE = 25

DEFAULT_COLLATERAL_DECIMALS = 6


class LimitlessClient:
    def __init__(self, http):
        self._http = http

    def fetch_active_markets(self, limit=25):
        """Fetch up to `limit` active markets, deduplicated by slug.

        Pages of exactly PAGE_SIZE entries are walked until the
        limit is reached or the venue-reported totalMarketsCount is
        covered. A page that adds no new entry raises NormalizeError
        (error_type "no_progress") instead of looping or silently
        truncating. Any page request failing fails the whole fetch
        (fail-closed), never a partial list.
        """
        limit = int(limit)
        collected = []
        seen_slugs = set()
        page = 1
        while len(collected) < limit:
            url = "%s/markets/active?limit=%d&page=%d" % (
                API_BASE, PAGE_SIZE, page)
            data = self._http.get_json(url)
            if (not isinstance(data, dict)
                    or not isinstance(data.get("data"), list)):
                raise NormalizeError(
                    "limitless markets payload malformed",
                    error_type="malformed_payload")
            fresh = []
            for entry in data["data"]:
                slug = entry.get("slug") if isinstance(entry, dict) \
                    else None
                if slug:
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                fresh.append(entry)
            if not fresh:
                raise NormalizeError(
                    "limitless markets page %d added no new entries "
                    "before the limit of %d was reached" % (page, limit),
                    error_type="no_progress")
            collected.extend(fresh)
            total = data.get("totalMarketsCount")
            if isinstance(total, int) and len(collected) >= total:
                break
            page += 1
        return collected[:limit]

    def fetch_orderbook(self, slug):
        url = "%s/markets/%s/orderbook" % (API_BASE, slug)
        data = self._http.get_json(url)
        if not isinstance(data, dict) or "bids" not in data or "asks" not in data:
            raise NormalizeError(
                "limitless orderbook malformed for %s" % slug,
                error_type="malformed_payload")
        return data


def is_group_container(market):
    """True for a parent container entry: it carries a nested
    `markets` list of child markets and has no book of its own."""
    return (isinstance(market, dict)
            and isinstance(market.get("markets"), list)
            and len(market["markets"]) > 0)


def is_amm_market(market):
    """True when the venue trades the market through an AMM, so it
    has no order book by design."""
    return isinstance(market, dict) and market.get("tradeType") == "amm"


def expand_markets(markets):
    """Flatten active-list entries into leaf markets.

    Returns (leaves, stats). Group containers are replaced by their
    child markets; each child is stamped with group_slug and
    group_title from the container and inherits the container's
    tradeType when it does not carry one of its own. A container
    with an empty or missing child list counts as
    skipped_empty_group. An entry that is not a JSON object counts
    as malformed. Every other entry passes through unchanged.
    """
    leaves = []
    stats = {"skipped_empty_group": 0, "malformed": 0}
    for entry in markets:
        if not isinstance(entry, dict):
            stats["malformed"] += 1
            continue
        if entry.get("marketType") == "group":
            children = entry.get("markets")
            if not isinstance(children, list) or not children:
                stats["skipped_empty_group"] += 1
                continue
            for child in children:
                if not isinstance(child, dict):
                    stats["malformed"] += 1
                    continue
                leaf = dict(child)
                leaf["group_slug"] = entry.get("slug")
                leaf["group_title"] = entry.get("title")
                if leaf.get("tradeType") is None:
                    leaf["tradeType"] = entry.get("tradeType")
                leaves.append(leaf)
            continue
        leaves.append(entry)
    return leaves, stats


def collateral_decimals(market):
    """Decimals of the market's collateral token (default 6)."""
    token = market.get("collateralToken") if isinstance(market, dict) \
        else None
    if isinstance(token, dict):
        raw = token.get("decimals")
        if isinstance(raw, bool):
            return DEFAULT_COLLATERAL_DECIMALS
        if isinstance(raw, int) and raw >= 0:
            return raw
        if isinstance(raw, str) and raw.isdigit():
            return int(raw)
    return DEFAULT_COLLATERAL_DECIMALS


def convert_levels(levels, decimals):
    """Convert fixed-point raw sizes to whole collateral units.

    The division uses Decimal so the conversion is exact before the
    schema layer validates and floats the values; no float rounding
    is involved in the scaling itself. Levels whose size cannot be
    parsed pass through untouched and are dropped by the schema
    layer's own validation, and so does a side that is not a list.
    """
    if not isinstance(levels, list):
        return levels
    factor = Decimal(10) ** int(decimals)
    converted = []
    for lvl in levels:
        if not isinstance(lvl, dict) or "size" not in lvl:
            converted.append(lvl)
            continue
        try:
            size = Decimal(str(lvl["size"])) / factor
        except (InvalidOperation, ValueError, ArithmeticError):
            converted.append(lvl)
            continue
        entry = dict(lvl)
        entry["size"] = float(size)
        converted.append(entry)
    return converted


def is_placeholder_prices(market):
    """True when the venue serves the [0.5, 0.5] stub price pair."""
    prices = market.get("prices")
    if not isinstance(prices, list) or len(prices) != 2:
        return False
    try:
        return float(prices[0]) == 0.5 and float(prices[1]) == 0.5
    except (TypeError, ValueError):
        return False


def normalize_market(market, book, book_attempted=True):
    """Build the Yes-side record for one Limitless leaf market."""
    if not isinstance(market, dict) or "slug" not in market:
        raise NormalizeError("limitless market entry malformed",
                             error_type="malformed_payload")
    tokens = market.get("tokens") or {}
    extra = []
    if book_attempted and book is None:
        extra.append(FLAG_BOOK_FETCH_FAILED)
    if is_amm_market(market):
        extra.append(FLAG_AMM_MARKET)
    decimals = collateral_decimals(market)
    raw_bids = convert_levels(book.get("bids") if book else [], decimals)
    raw_asks = convert_levels(book.get("asks") if book else [], decimals)
    record = build_record(
        platform="limitless",
        market_id=market.get("id"),
        slug=market.get("slug"),
        title=market.get("title"),
        outcome="Yes",
        token_id=tokens.get("yes"),
        raw_bids=raw_bids,
        raw_asks=raw_asks,
        source="%s/markets/%s/orderbook" % (API_BASE, market.get("slug")),
        extra_flags=extra,
        placeholder_hint=is_placeholder_prices(market),
    )
    record["collateral_decimals"] = decimals
    if market.get("group_slug") is not None:
        record["group_slug"] = market.get("group_slug")
    if market.get("group_title") is not None:
        record["group_title"] = market.get("group_title")
    return record


def snapshot(http, limit=25, stats=None):
    """Fetch active Limitless markets and their books; return records.

    Group containers are expanded into their child markets first, so
    the record count can differ from `limit` (which counts
    active-list entries). Only FUNDED, non-expired markets are
    fetched; all other markets are counted as skips in `stats` when
    a stats dict is supplied. AMM markets are not fetched (no book
    exists by design) and are flagged AMM_MARKET. Any other book
    fetch failure keeps the record, flags it BOOK_FETCH_FAILED, and
    the batch continues. Expanded leaves are deduplicated by slug.
    """
    client = LimitlessClient(http)
    markets = client.fetch_active_markets(limit=limit)
    leaves, expand_stats = expand_markets(markets)
    counters = {
        "list_entries": len(markets),
        "leaf_markets": len(leaves),
        "skipped_empty_group": expand_stats["skipped_empty_group"],
        "malformed": expand_stats["malformed"],
        "skipped_status": 0,
        "skipped_expired": 0,
        "skipped_unknown_status": 0,
        "skipped_duplicate_slug": 0,
        "book_fetches": 0,
        "book_status_codes": {},
    }

    def note_code(key):
        codes = counters["book_status_codes"]
        codes[key] = codes.get(key, 0) + 1

    records = []
    seen_slugs = set()
    for market in leaves:
        slug = market.get("slug")
        if slug:
            if slug in seen_slugs:
                counters["skipped_duplicate_slug"] += 1
                continue
            seen_slugs.add(slug)
        status = market.get("status")
        if status is None:
            counters["skipped_unknown_status"] += 1
            continue
        if status != "FUNDED":
            counters["skipped_status"] += 1
            continue
        if market.get("expired") is True:
            counters["skipped_expired"] += 1
            continue
        if is_amm_market(market):
            record = normalize_market(market, None, book_attempted=False)
            record["fetch_status_code"] = None
            record["fetch_error_type"] = None
            records.append(record)
            continue
        if not slug:
            # No slug means no book request can even be addressed:
            # fail this one record closed and keep the batch going.
            record = normalize_market(market, None)
            record["fetch_status_code"] = None
            record["fetch_error_type"] = "validation"
            note_code("validation")
            records.append(record)
            continue
        counters["book_fetches"] += 1
        try:
            book = client.fetch_orderbook(slug)
        except NormalizeError as exc:
            record = normalize_market(market, None)
            record["fetch_status_code"] = exc.status_code
            record["fetch_error_type"] = exc.error_type
            key = str(exc.status_code) if exc.status_code is not None \
                else (exc.error_type or "unknown")
            note_code(key)
            records.append(record)
            continue
        record = normalize_market(market, book)
        record["fetch_status_code"] = 200
        record["fetch_error_type"] = None
        note_code("200")
        records.append(record)
    counters["records"] = len(records)
    # Explicit skipped summary: every skip reason with its count, so
    # a reader never has to reconstruct why entries produced no
    # record. The categories are itemized one by one. Four of them
    # act at the leaf stage (status, expired, unknown status,
    # duplicate slug): their sum is skipped_total, and it reconciles
    # exactly against the expanded leaf count:
    # records + skipped_total == leaf_markets. The other two
    # (empty group, malformed) act at the list-entry stage, before
    # expansion, so those entries never became leaves and are not
    # part of skipped_total.
    skipped = {
        "skipped_status": counters["skipped_status"],
        "skipped_expired": counters["skipped_expired"],
        "skipped_unknown_status": counters["skipped_unknown_status"],
        "skipped_empty_group": counters["skipped_empty_group"],
        "skipped_duplicate_slug": counters["skipped_duplicate_slug"],
        "malformed": counters["malformed"],
    }
    counters["skipped"] = skipped
    counters["skipped_total"] = (
        counters["skipped_status"] + counters["skipped_expired"]
        + counters["skipped_unknown_status"]
        + counters["skipped_duplicate_slug"])
    if stats is not None:
        stats.update(counters)
    return records
