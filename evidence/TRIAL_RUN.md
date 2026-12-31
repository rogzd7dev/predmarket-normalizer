# Trial run evidence (2026-12-31, Bangkok)

One real read-only trial run of predmarket-normalizer against the
live public APIs. No accounts, no keys, no orders. All commands ran
on the server copy of this package.

## Unit tests

Command:

    python3 -W error::ResourceWarning -m unittest discover -s tests

Result: Ran 73 tests, OK, exit code 0, no warnings. Full log:
test_run.txt in this directory. On top of the previous suite, the
new regression tests cover, item by item:

- The four fee cases: fees disabled with no fee schedule is a
  known zero fee; fees enabled with a fee schedule computes the
  fee from the schedule rate and exponent (exponent defaults
  to 1); fees enabled with no fee schedule is an unknown fee and
  blocks any alert; a missing or null fees-enabled flag is an
  unknown fee and blocks any alert.
- The six alert cases: a closed group (explicitly not augmented,
  complete leg set, known fee, positive top-of-book sizes,
  fee-adjusted sum below 0.98) alerts; breaking exactly one
  condition at a time — a missing leg, an unknown fee, a zero
  size, an unknown group state, or a fee-adjusted sum at or above
  0.98 — never alerts.
- The skipped summary: a snapshot itemizes every skip reason with
  its count, and the record count plus the leaf-stage skipped
  total equals the expanded leaf market count.
- The amm bucket: an AMM market lands in the amm bucket, not in
  empty_placeholder.
- The scan group distribution: a scan reports how many groups are
  open, closed and unknown, how many are incomplete, and how many
  have an unknown fee.
- The completeness and state regressions, each exercised through
  a full scan over faked transport: a leg that never enters its
  group because its group id or its negRisk flag is missing makes
  the group incomplete (the expected leg count comes from the
  parent event's full markets list); in an event hosting several
  groups, a market whose group cannot be determined makes every
  group of that event incomplete; a group whose augmented flag is
  given by neither the event nor any market is unknown and never
  alerts; a leg missing acceptingOrders, or carrying closed true
  with acceptingOrders null, makes the group unknown, while an
  event that simply does not carry acceptingOrders does not; and
  a leg whose outcomes carry no Yes entry is incomplete with a
  yes_outcome_missing reason instead of silently pricing its
  first token.

## Snapshot, Limitless, limit 300

Command:

    python3 -m predmarket_normalizer.cli snapshot --platform limitless --limit 300 --out evidence/snapshot_limitless_300.json

Exit code 0 (snapshot_300_exit.txt), stderr empty
(snapshot_300_stderr.txt).

- The venue reported 250 active-list entries in total, so paging
  stopped at the venue total before the requested 300. The 250
  entries expanded to 860 leaf markets; 92 leaves were skipped by
  the status gate (all 92 under skipped_status; skipped_expired,
  skipped_unknown_status, skipped_empty_group,
  skipped_duplicate_slug and malformed were all 0), leaving 768
  records. Records plus skipped_total: 768 + 92 = 860, the
  expanded leaf count.
- Book fetches: 765 attempts, all HTTP 200. Status code
  distribution: 200: 765.
- Quality flag counts: SINGLE_SIDED 42, EMPTY_BOOK 296,
  PLACEHOLDER_PRICE 291, AMM_MARKET 3.
- Mutually exclusive bucket counts: two_sided 430, single_sided
  42, empty_placeholder 293, fetch_failed 0, amm 3; the five
  buckets sum to 768, the record count.

## Sample market size check

The market "US recession by end of 2026" (the venue title carries
a trailing question mark) was checked against the venue API at
the same moment, in evidence/sample_check_limitless.json:

- Tool best bid size 500.0; venue raw best bid size 500000000;
  500000000 / 1000000 = 500.0. Match.
- Tool best ask size 1000.0; venue raw best ask size 1000000000;
  1000000000 / 1000000 = 1000.0. Match.
- Best bid and best ask prices also matched on both sides
  (0.003 and 0.993).

## NegRisk scan

Command:

    python3 -m predmarket_normalizer.cli scan --limit 500 --out evidence/scan_negrisk.json

Exit code 0 (scan_exit.txt), stderr empty (scan_stderr.txt).

- 500 events scanned, 3378 markets, 48 NegRisk groups, 0 alerts.
- Group distribution: open 23, closed 19, unknown 6;
  complete_false 31; fee_known_false 0.
- In this scan, no group met all of the alert conditions at the
  same time, so this scan produced no alerts.

## Quick demo (offline)

Command:

    python3 examples/quick_demo.py

Exit code: 0. Output: quick_demo_output.txt in this directory.

## Data transcription note

Venue market titles in the archived JSON outputs originally
contained currency symbols; in the archived copies those symbols
were transcribed to the prefix "USD " so the package stays free of
currency symbols. No numeric field, flag, or count was changed by
that transcription, and every file was re-parsed as JSON afterwards.
