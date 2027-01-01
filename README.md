# predmarket-normalizer

Read-only data tooling for prediction markets. It fetches public order
book data from Polymarket (Gamma + CLOB) and Limitless, normalizes both
into one unified L2 schema, flags data-quality problems, and monitors
Polymarket NegRisk multi-outcome groups for genuine closed-set
deviations.

Pure Python standard library. No dependencies, no accounts, no keys,
no trading endpoints. It never places, signs, or submits an order.

## Features

- Unified L2 order book records for Polymarket and Limitless.
- Data-quality flags that keep venue inconsistencies visible instead
  of hiding them (empty books, placeholder prices, failed book
  fetches, crossed books, single-sided books).
- NegRisk deviation monitor with a hard rule against alerting on
  open (augmented) or incomplete groups.
- Fail-closed CLI: any fetch or parse failure exits with code 2 and
  leaves no partial output file behind; successful writes are atomic.

## Unified L2 schema

Every normalized record is a JSON object with these fields:

| field | meaning |
| --- | --- |
| platform | `polymarket` or `limitless` |
| market_id | platform-native market id (string) |
| slug | platform-native slug |
| title | market title |
| outcome | outcome the book belongs to (for example `Yes`) |
| token_id | platform-native outcome token id |
| timestamp | ISO-8601 UTC fetch time |
| bids | list of `{price, size}`, best (highest) first |
| asks | list of `{price, size}`, best (lowest) first |
| best_bid / best_ask | top of book prices, or null |
| mid / spread | derived from top of book, or null |
| best_bid_size / best_ask_size | size available at top of book |
| quality_flags | data-quality labels, see below |
| source | URL the book was fetched from |

Prices are decimal fractions between 0 and 1. Polymarket sizes are
shares as returned by the CLOB API. Limitless sizes are converted
from the venue's fixed-point raw units into whole collateral units
(see the Limitless section below).

Two adapters add their own fields on top of the shared schema:

- Limitless records carry `fetch_status_code` and `fetch_error_type`
  (the structured outcome of the book fetch: 200 and null on
  success, the failing HTTP status code and error category on
  failure, both null when no request was made), `collateral_decimals`
  (the decimals used for the size conversion), and — for records
  expanded from a group container — `group_slug` and `group_title`.
- Polymarket records carry `source_timestamp` and `source_hash`: the
  venue's own time (ISO-8601 UTC) and hash of the book, or null when
  the venue does not give them. The shared `timestamp` field is only
  the local fetch time, so use `source_timestamp` to judge how old a
  book is.
- Polymarket records also carry `gamma_best_bid` and `gamma_best_ask`:
  Gamma's own top-of-book indications, kept as reference fields only.
  Deviation math never uses them; it reads the CLOB book itself.

## Quality flags

- `EMPTY_BOOK` — no bids and no asks at all.
- `SINGLE_SIDED` — only one side of the book is present.
- `PLACEHOLDER_PRICE` — the venue serves the stub price pair 0.5 / 0.5
  with no real depth behind it (Limitless does this for markets that
  are not yet funded or are inactive). Such prices are placeholders,
  not traded prices.
- `CROSSED_BOOK` — best bid is above best ask.
- `BOOK_FETCH_FAILED` — the per-market book request failed; the record
  is kept with empty levels so the failure stays visible.
- `AMM_MARKET` — the venue trades this market through an automated
  market maker, so it has no order book by design. The record is kept
  with empty levels and this flag, and it is not counted as a failed
  book fetch.
- `MALFORMED_BOOK` — the book was fetched, but part of it is
  unreadable: a side is missing or not a list, or a level has a price
  or size that is not a finite number in range. Unreadable levels are
  dropped, and a side lost this way is never reported as empty.

Levels with size 0 carry no order, so they are dropped without a flag.

## Quality buckets (mutually exclusive counts)

Alongside the per-flag counts, every snapshot reports
`quality_bucket_counts`: each record lands in exactly one bucket, so
the six bucket counts always sum to the total record count. First
match wins, in this priority order:

1. `fetch_failed` — `BOOK_FETCH_FAILED` is present.
2. `amm` — `AMM_MARKET` is present. AMM markets have no order book
   by design, so they are counted in their own bucket and never
   mixed into `empty_placeholder`, even though their records carry
   empty levels.
3. `malformed` — `MALFORMED_BOOK` is present.
4. `empty_placeholder` — `EMPTY_BOOK` or `PLACEHOLDER_PRICE` is
   present (an empty book, with or without the venue stub price).
5. `single_sided` — `SINGLE_SIDED` is present.
6. `two_sided` — none of the above (a readable book with quotes on
   both sides; a crossed book also lands here and keeps its
   `CROSSED_BOOK` flag). The `two_sided` bucket only means that
   both sides of the book carry a quote; it does not mean the
   market has good liquidity.

The per-flag counts (`quality_flag_counts`) are not mutually
exclusive — one record can carry several flags — and are reported in
parallel with the bucket counts.

## Limitless paging, status gating, groups and AMM markets

Limitless caps one markets page at 25 entries. The adapter always
requests pages of exactly 25 and walks the `page` parameter,
deduplicates entries by slug as they arrive (first occurrence wins),
and truncates to the requested limit at the end. If a page adds no
new entry before the limit is reached, the fetch fails with a
`no_progress` error instead of looping or silently returning a
truncated list.

Only live, funded markets are book-fetched: a market is fetched
only when its `status` is exactly `FUNDED` and its `expired` field
is not true. Markets with any other status are counted as skipped,
and markets whose payload carries no `status` are counted
separately as unknown-status skips. Skipped markets produce no
records and never count as failed fetches. The snapshot output
reports all of these counters under `limitless_stats`, together
with `book_status_codes`: the distribution of HTTP status codes
across every book fetch attempt. The stats also carry an explicit
`skipped` summary that itemizes every skip reason with its count —
`skipped_status`, `skipped_expired`, `skipped_unknown_status`,
`skipped_empty_group`, `skipped_duplicate_slug` and `malformed` —
plus `skipped_total`, the sum of the leaf-stage skip reasons
(status, expired, unknown status and duplicate slug), which
reconciles exactly with the record count: records plus
`skipped_total` equals the expanded leaf market count
(`leaf_markets`). The empty-group and malformed counts act before
expansion, so those entries never became leaves and are not part
of `skipped_total`.

Some entries in the active list are group containers: parent
entries that carry a nested list of child markets and have no order
book of their own. The adapter expands each container into its
child markets and fetches every child book by the child's own slug,
so containers never count as failed fetches and the snapshot record
count can differ from the requested limit, which counts active-list
entries. Each child record is stamped with the container's
`group_slug` and `group_title`, and a child inherits the container's
trade type when it does not carry one of its own. A container with
an empty or missing child list is counted as `skipped_empty_group`;
a list entry that is not a JSON object is counted as `malformed`.

Limitless entries whose trade type is `amm` have no order book by
design. They are not fetched; their records carry the `AMM_MARKET`
flag instead of `BOOK_FETCH_FAILED`.

Order book sizes arrive as fixed-point integers in the market's
collateral token base units. They are converted to whole collateral
units with exact decimal arithmetic, using the market's
`collateralToken.decimals` (default 6 when the payload does not
carry it); the decimals used are reported on every record as
`collateral_decimals`.

One market's book failure never aborts the batch: the record is
kept, flagged `BOOK_FETCH_FAILED`, and stamped with the structured
`fetch_status_code` and `fetch_error_type` of the failure, and the
snapshot continues with the next market. A market with an empty
slug cannot be fetched at all; it is kept as a failed record with
`fetch_error_type` `validation` and no request is made.

## NegRisk deviation monitor

A NegRisk group is a set of mutually exclusive markets sharing one
`negRiskMarketID`. For each group the monitor reports:

- `sum_best_ask` — raw sum of the legs' Yes best asks, read from the
  CLOB books (never from Gamma metadata; Gamma's `bestAsk` rides
  along per leg as `gamma_best_ask`, a reference field only).
- `fee_total` and `net_sum` — fee-adjusted sum. Fees are read from
  Gamma itself, with exactly four cases per leg: `feesEnabled`
  false with no `feeSchedule` means the fee is known and is exactly
  zero; `feesEnabled` true with a `feeSchedule` means the fee is
  known and the per-leg fee is
  `rate * (price * (1 - price)) ** exponent`, where `exponent`
  comes from the schedule and defaults to 1; `feesEnabled` true
  with no `feeSchedule` means the fee is unknown; and a missing or
  null `feesEnabled` also means the fee is unknown. When any leg's
  fee is unknown the group reports `fee_known: false` and can never
  alert, because its net sum would be understated.
- `net_deviation` — `1 - net_sum`.
- `bottleneck_leg` — the leg whose best-ask size is smallest; it caps
  how many complete sets can actually be bought.
- `expected_legs` and `actual_legs` — the leg count in the parent
  event's full markets list versus the legs that reached the
  analysis.
- `group_state` — three-valued, see below.
- `incomplete_reasons` and `fetch_failures` — why a group is not
  complete, and the structured reason (HTTP status code and error
  type) behind every failed book fetch.
- `alert` — true only for a complete group in state `closed` with a
  known fee whose fee-adjusted net sum is below the threshold
  (default 0.98).

At the scan level, the output also reports a `group_distribution`
summary over all groups found: how many groups are in state
`open`, `closed` and `unknown`, how many groups are not complete
(`complete_false`), and how many groups have an unknown fee
(`fee_known_false`).

In the most recent scan recorded with this package, no group met
all of the alert conditions at the same time, so this scan
produced no alerts.

A leg's best ask and its size always come from the same level of the
same CLOB book. A level counts only when its price is finite and
strictly between 0 and 1 and its size is finite and greater than 0.
Each leg's Yes token is resolved by parsing `clobTokenIds` once and
matching the token index against the `outcomes` list.

Group state is three-valued:

- `open` — any leg (or the parent event) is `negRiskAugmented`: the
  venue may still add outcomes, so the visible legs are not a closed
  set and their ask sum carries no closed-set meaning. Open groups
  never alert; live probing has found that superficially cheap
  groups were open groups, so the monitor treats them as
  informational only.
- `closed` — the augmented flag is explicitly known to be off (the
  event or a market explicitly reports `negRiskAugmented` false),
  and every leg consistently reports a live, fixed set: `closed`
  false, `active` true, `acceptingOrders` true. The parent event
  must agree on every one of those fields it actually carries; an
  event that does not carry a field does not block the group.
- `unknown` — the augmented flag is given by neither the event nor
  any market, a leg is missing one of `closed`, `active` or
  `acceptingOrders` or carries a wrong value for one of them,
  state fields contradict each other, or a market is no longer
  live. Unknown groups never alert.

The scan reads Gamma `/events` with pagination (page size 50) and
groups each event's full markets list, so a group always arrives
with its complete leg set. The augmented flag is honored from every
place Gamma exposes it: the market top level, nested `leg.events[*]`
entries, and the parent event object. Events repeated across pages are
kept once, by id. A full page with nothing new before the limit is
reached fails the scan with a `no_progress` error.

Incomplete groups never alert either. A group is incomplete when the
actual leg count differs from the expected count taken from the
parent event's full markets list, when a market carries a group id
but is not flagged `negRisk` and so never entered its group, when a
market's group cannot be determined (no `negRisk` flag or no
`negRiskMarketID`), when it has fewer than 2 legs, when legs are
duplicated, when a leg's state fields are missing or wrong, when a
leg has no `Yes` outcome (its Yes token is never guessed from the
first token), when a leg's token list cannot be parsed, or when
any leg lacks a valid best ask level in its CLOB book; the reasons
are itemized in `incomplete_reasons`.

## CLI

```bash
# Normalized snapshot of both platforms (JSON to stdout or --out file)
python3 -m predmarket_normalizer.cli snapshot --platform all --limit 10 --out snap.json

# NegRisk scan over Gamma events (paged; --limit counts events)
python3 -m predmarket_normalizer.cli scan --limit 500 --threshold 0.98 --out scan.json

# Validate and re-emit an existing JSON export
python3 -m predmarket_normalizer.cli json --in snap.json
```

Fail-closed contract: any fetch or parse failure prints the error to
stderr and exits with code 2. No output file is created or modified on
failure; successful writes are atomic (temp file plus rename). Output
is always strict JSON: NaN and infinity are refused, never written.

HTTP 429, HTTP 5xx and network failures are tried up to three times,
with waits of 1 and 4 seconds or the venue's numeric `Retry-After` when
that is longer. A `Retry-After` above 60 seconds ends the request.

## Quick demo (offline)

A self-contained demo ships in `examples/quick_demo.py`. It uses only
fixture data defined in the file itself — no network access — and
shows normalization into the unified schema plus the NegRisk open
group guard described above:

```bash
python3 examples/quick_demo.py
```

It exits with code 0 when every demo assertion holds.

## Development and testing

Requirements: Python 3.11 or newer. There are no third-party
dependencies; everything runs on the standard library alone.

Run the full unit test suite with:

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests
```

The tests fake only the transport layer (recorded HTTP fixtures);
all normalization, grouping, fee math and CLI logic under test is
real. The suite currently contains 96 tests. Continuous integration
runs the same command on Python 3.11 and Python 3.12.

## Disclaimer

This project is a read-only data tool. It does not place orders, hold
funds, or provide execution of any kind, and nothing in this project
constitutes trading advice, financial advice, or a recommendation to
buy or sell anything. Market data may be incomplete, delayed, or
wrong; verify independently before relying on it.

## License

MIT. See `LICENSE`.
