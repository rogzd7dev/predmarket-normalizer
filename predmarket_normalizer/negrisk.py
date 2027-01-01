"""NegRisk multi-outcome deviation monitor (Polymarket).

A NegRisk group is a set of mutually exclusive Yes/No markets sharing
one negRiskMarketID. For a *closed* group (a fixed, complete set of
outcomes), buying every Yes leg pays out exactly 1 USD per share set
at resolution, so a fee-adjusted sum of best asks below 1 signals a
real deviation. For an *augmented* group (negRiskAugmented), the
venue may still add further outcomes: the set is open, the sum has
no closed-set meaning, and it must never raise an arbitrage alert.
Live probing found every superficially cheap group was augmented;
this module encodes that lesson as a hard rule.

Prices and depth come from the CLOB book of each leg's Yes token,
never from Gamma metadata: Gamma's bestAsk is carried as a reference
field only, because the two sources can disagree. A leg's best ask
and its size are always read from the same book, and a level only
counts when its price is a finite number strictly between 0 and 1
and its size is finite and greater than 0.

Fees are read from Gamma itself, with exactly four cases:

  feesEnabled false and no feeSchedule
      the venue charges no fee on this leg: the fee is known and
      is exactly zero.
  feesEnabled true and a feeSchedule with a valid rate
      the fee is known and follows the schedule (below).
  feesEnabled true but no feeSchedule
      the fee is unknown: the venue says fees apply but does not
      disclose their size.
  feesEnabled missing or None
      the fee is unknown: the venue did not state whether fees
      apply at all.

If any leg's fee is unknown, the group reports fee_known false and
can never alert, because the net sum would be understated. The
per-leg fee shape is the venue's published one, where exponent
comes from the feeSchedule and defaults to 1 when the schedule
does not carry it:
fee = rate * (price * (1 - price)) ** exponent.

Group state is three-valued:
  open     any leg (or the parent event) is negRiskAugmented: the
           venue may still add outcomes;
  closed   the augmented flag is explicitly known to be off (an
           event or a market explicitly reports negRiskAugmented
           false), and every state-bearing source consistently
           reports a live, fixed set: each leg carries closed
           false, active true, acceptingOrders true, and the
           parent event agrees on every one of those fields it
           actually carries;
  unknown  anything else: the augmented flag is given by neither
           the event nor any market, a leg is missing one of
           closed/active/acceptingOrders or carries a wrong value
           for one of them, state fields contradict each other, or
           a market is no longer live. Unknown groups never alert.

Completeness is checked against the event's full markets list: the
scan records expected_legs (every market in the parent event, per
group) and actual_legs (legs that reached the analysis). A market
that carries a group id but is not flagged negRisk, a market whose
group cannot be determined, a leg whose state fields are missing
or wrong, a leg with no Yes outcome, a mismatch between expected
and actual legs, fewer than 2 legs, duplicated legs, an
unparsable token list, a missing or invalid best ask, or missing
book depth marks the group incomplete, with the reasons itemized
in incomplete_reasons, and incomplete groups never alert.
"""

import math

from .errors import NormalizeError
from .polymarket import (PolymarketClient, parse_outcomes,
                         parse_token_ids)

DEFAULT_THRESHOLD = 0.98


def group_legs(markets):
    """Group Gamma markets by negRiskMarketID (negRisk markets only)."""
    groups = {}
    for market in markets:
        if not isinstance(market, dict):
            continue
        if market.get("negRisk") is not True:
            continue
        gid = market.get("negRiskMarketID")
        if not gid:
            continue
        groups.setdefault(gid, []).append(market)
    return groups


def leg_augmented_status(leg):
    """Three-valued negRiskAugmented status of one leg.

    Returns True when any source (market top level, the stamped
    parent event flag, nested leg.events[*] entries, or a nested
    leg.event object) explicitly reports True; False when no source
    reports True but at least one explicitly reports False; and
    None when no source reports the flag at all. Gamma exposes the
    flag in three places depending on the endpoint; checking only
    the top level misclassified the live 2028 election and
    nomination groups as closed.
    """
    if not isinstance(leg, dict):
        return None
    values = [leg.get("negRiskAugmented"),
              leg.get("_event_neg_risk_augmented")]
    nested = leg.get("events")
    if isinstance(nested, list):
        for event in nested:
            if isinstance(event, dict):
                values.append(event.get("negRiskAugmented"))
    single = leg.get("event")
    if isinstance(single, dict):
        values.append(single.get("negRiskAugmented"))
    if any(value is True for value in values):
        return True
    if any(value is False for value in values):
        return False
    return None


def leg_is_augmented(leg):
    """True when a leg is explicitly flagged negRiskAugmented."""
    return leg_augmented_status(leg) is True


def group_augmented_status(legs, event=None):
    """Three-valued negRiskAugmented status of a whole group.

    True when any leg or the parent event explicitly reports True;
    False when no source reports True but at least one leg or the
    parent event explicitly reports False; None when neither the
    event nor any market gives the flag at all.
    """
    values = [leg_augmented_status(leg) for leg in legs]
    if isinstance(event, dict):
        values.append(event.get("negRiskAugmented"))
    if any(value is True for value in values):
        return True
    if any(value is False for value in values):
        return False
    return None


def is_augmented(legs):
    """A group is open when any leg carries negRiskAugmented."""
    return any(leg_is_augmented(leg) for leg in legs)


def flatten_event_markets(events):
    """Flatten Gamma events into a market list for grouping.

    The parent event negRiskAugmented flag is stamped onto each leg so
    the group analysis sees it even though Gamma leaves the market
    level flag empty inside /events payloads.
    """
    markets = []
    for event in events:
        if not isinstance(event, dict):
            continue
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            leg = dict(market)
            if event.get("negRiskAugmented") is True:
                leg["_event_neg_risk_augmented"] = True
            elif event.get("negRiskAugmented") is False:
                leg["_event_neg_risk_augmented"] = False
            markets.append(leg)
    return markets


def yes_token_id(leg):
    """Resolve a leg's Yes token id, parsing clobTokenIds once.

    The token list is matched against the outcomes list: the token
    at the index of the "Yes" outcome wins. When the outcomes list
    carries no "Yes" entry there is no usable Yes token: guessing
    the first token could silently price the wrong outcome, so
    None is returned and the caller records yes_outcome_missing.
    Returns None when the leg has no usable token. Raises
    NormalizeError when clobTokenIds is unparsable.
    """
    tokens = parse_token_ids(leg)
    if not tokens:
        return None
    outcomes = parse_outcomes(leg)
    if "Yes" in outcomes:
        idx = outcomes.index("Yes")
        if idx < len(tokens):
            return tokens[idx]
        return None
    return None


def leg_fee(leg):
    """Return (fee_known, rate, exponent) for one leg.

    The four cases (see the module docstring):
      feesEnabled false with no feeSchedule -> (True, 0.0, 1.0):
      fees are off, so the fee is known to be exactly zero.
      feesEnabled true with a feeSchedule carrying a valid rate
      -> (True, rate, exponent), exponent defaulting to 1.
      feesEnabled true without a feeSchedule -> unknown.
      feesEnabled missing or None -> unknown.
    A schedule whose rate (or exponent, when present) is not a
    finite, non-negative number is also unknown.
    """
    if not isinstance(leg, dict):
        return False, None, None
    enabled = leg.get("feesEnabled")
    if enabled is False:
        # Fees are switched off for this leg; whether or not a
        # schedule is attached, the charged fee is zero.
        return True, 0.0, 1.0
    if enabled is not True:
        return False, None, None
    schedule = leg.get("feeSchedule")
    if not isinstance(schedule, dict):
        return False, None, None
    rate = schedule.get("rate")
    if isinstance(rate, bool) or rate is None:
        return False, None, None
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return False, None, None
    if not math.isfinite(rate) or rate < 0:
        return False, None, None
    exponent = schedule.get("exponent", 1)
    if isinstance(exponent, bool) or exponent is None:
        return False, None, None
    try:
        exponent = float(exponent)
    except (TypeError, ValueError):
        return False, None, None
    if not math.isfinite(exponent) or exponent < 0:
        return False, None, None
    return True, rate, exponent


def leg_best_ask_gamma(leg):
    """Gamma's own bestAsk indication for a leg (reference only)."""
    ask = leg.get("bestAsk")
    try:
        value = float(ask)
    except (TypeError, ValueError):
        return None
    # Written so that NaN is rejected as well.
    if not 0 < value < 1:
        return None
    return value


def best_ask_level(book):
    """Best (price, size) ask level of one CLOB book, or None.

    Price and size always come from the same level of the same book.
    A level counts only when its price is finite and strictly
    between 0 and 1 and its size is finite and greater than 0.
    """
    if not isinstance(book, dict):
        return None
    raw_asks = book.get("asks")
    if not isinstance(raw_asks, list):
        return None
    asks = []
    for lvl in raw_asks:
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(price) or not math.isfinite(size):
            continue
        if not 0.0 < price < 1.0 or size <= 0:
            continue
        asks.append((price, size))
    if not asks:
        return None
    asks.sort(key=lambda x: x[0])
    return asks[0]


def best_ask_depth(book):
    """Size available at the best (lowest) ask level of a CLOB book."""
    level = best_ask_level(book)
    return level[1] if level is not None else None


STATE_FIELDS = (("closed", False), ("active", True),
                ("acceptingOrders", True))


def state_problems(legs, event=None):
    """Itemize why the group state cannot be verified as closed.

    Every leg must carry closed, active and acceptingOrders, each
    with its live-set value (closed false, active true,
    acceptingOrders true); a leg missing any of them, or carrying
    a wrong value, is itemized here. The parent event is checked
    only for the fields it actually carries: an event that does
    not carry acceptingOrders, say, must not condemn every group,
    but an event field that is present with a wrong value does.
    """
    problems = []
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        for field, expected in STATE_FIELDS:
            if field not in leg or leg.get(field) is None:
                problems.append(
                    "state_field_missing: market %s missing %s"
                    % (leg.get("id"), field))
            elif leg.get(field) is not expected:
                problems.append(
                    "state_field_invalid: market %s %s=%r"
                    % (leg.get("id"), field, leg.get(field)))
    if isinstance(event, dict):
        for field, expected in STATE_FIELDS:
            if field in event and event.get(field) is not None \
                    and event.get(field) is not expected:
                problems.append(
                    "state_field_invalid: event %s=%r"
                    % (field, event.get(field)))
    return problems


def group_state(legs, event=None):
    """Three-valued group state: "open", "closed", or "unknown".

    Open wins first: any augmented leg, or an augmented parent
    event, means the venue may still add outcomes. Closed requires
    the augmented flag to be explicitly known off (the event or a
    market explicitly reports negRiskAugmented false) and a live
    fixed set with no state problems (see state_problems): every
    leg carries closed false, active true, acceptingOrders true,
    and the parent event agrees on every field it actually
    carries. Anything else is unknown.
    """
    augmented_status = group_augmented_status(legs, event=event)
    if augmented_status is True:
        return "open"
    if augmented_status is None:
        return "unknown"
    if state_problems(legs, event=event):
        return "unknown"
    return "closed"


def analyze_group(group_id, legs, books_by_token, threshold=DEFAULT_THRESHOLD,
                  expected_legs=None, event=None, failures_by_token=None,
                  extra_reasons=None):
    """Analyze one NegRisk group.

    books_by_token maps a leg's Yes token_id to its raw CLOB book
    dict, or None when the book could not be read. failures_by_token
    maps a Yes token_id to {"status_code": ..., "error_type": ...}
    describing why its book fetch failed. expected_legs is the leg
    count in the parent event's full markets list; event is the
    parent event object, used for the group state check.
    extra_reasons carries completeness problems found by the scan
    before grouping (markets that never reached a group); they are
    merged into incomplete_reasons.
    """
    failures_by_token = failures_by_token or {}
    augmented = is_augmented(legs)
    state = group_state(legs, event=event)
    actual_legs = len(legs)
    reasons = []
    if extra_reasons:
        reasons.extend(extra_reasons)
    reasons.extend(state_problems(legs, event=event))
    if group_augmented_status(legs, event=event) is None:
        reasons.append("neg_risk_augmented_unknown")
    if expected_legs is not None and int(expected_legs) != actual_legs:
        reasons.append("leg_count_mismatch: expected %d legs, got %d"
                       % (int(expected_legs), actual_legs))
    if actual_legs < 2:
        reasons.append("too_few_legs: %d" % actual_legs)
    leg_ids = [str(leg.get("id")) for leg in legs
               if isinstance(leg, dict)]
    if len(set(leg_ids)) != len(leg_ids):
        reasons.append("duplicate_legs")

    leg_rows = []
    raw_sum = 0.0
    fee_total = 0.0
    fee_known = True
    bottleneck = None
    fetch_failures = []
    seen_tokens = set()
    for leg in legs:
        row = {
            "market_id": str(leg.get("id")),
            "title": leg.get("groupItemTitle") or leg.get("question"),
            "best_ask": None,
            "best_ask_size": None,
            "gamma_best_ask": leg_best_ask_gamma(leg),
            "neg_risk_augmented": leg_is_augmented(leg),
            "book_fetch_failed": False,
        }
        known, rate, exponent = leg_fee(leg)
        if not known:
            fee_known = False
        try:
            yes_token = yes_token_id(leg)
        except NormalizeError:
            yes_token = None
            reasons.append("token_parse_failed: market %s"
                           % leg.get("id"))
        if yes_token is None:
            try:
                outcomes = parse_outcomes(leg)
            except NormalizeError:
                outcomes = []
            if "Yes" not in outcomes:
                reasons.append("yes_outcome_missing: market %s"
                               % leg.get("id"))
        if yes_token is not None:
            if yes_token in seen_tokens:
                reasons.append("duplicate_yes_token: %s" % yes_token)
            seen_tokens.add(yes_token)
        book = books_by_token.get(yes_token) if yes_token else None
        if yes_token is not None and yes_token in failures_by_token:
            row["book_fetch_failed"] = True
            failure = {"market_id": row["market_id"],
                       "token_id": yes_token}
            failure.update(failures_by_token[yes_token])
            fetch_failures.append(failure)
        level = best_ask_level(book) if book is not None else None
        if level is None:
            reasons.append("missing_best_ask: market %s" % leg.get("id"))
        else:
            price, size = level
            row["best_ask"] = price
            row["best_ask_size"] = size
            raw_sum += price
            if known:
                fee_total += rate * (price * (1.0 - price)) ** exponent
            if bottleneck is None or size < bottleneck["best_ask_size"]:
                bottleneck = row
        leg_rows.append(row)

    reasons = sorted(set(reasons))
    complete = not reasons
    net_sum = raw_sum + fee_total
    net_deviation = 1.0 - net_sum
    # Hard rules: open or unknown-state groups, groups with an
    # unknown fee, and incomplete groups never alert.
    alert = (state == "closed" and fee_known and complete
             and net_sum < threshold)
    return {
        "group_id": group_id,
        "leg_count": actual_legs,
        "expected_legs": (int(expected_legs)
                          if expected_legs is not None else actual_legs),
        "actual_legs": actual_legs,
        "complete": complete,
        "incomplete_reasons": reasons,
        "neg_risk_augmented": augmented,
        "group_type": "open" if augmented else "closed",
        "group_state": state,
        "fee_known": fee_known,
        "sum_best_ask": round(raw_sum, 6),
        "fee_total": round(fee_total, 6),
        "net_sum": round(net_sum, 6),
        "net_deviation": round(net_deviation, 6),
        "threshold": threshold,
        "bottleneck_leg": bottleneck,
        "alert": alert,
        "fetch_failures": fetch_failures,
        "legs": leg_rows,
    }


def scan(http, limit=500, threshold=DEFAULT_THRESHOLD):
    """Fetch Gamma events (paged), group their NegRisk markets, analyze.

    Events are paged via Gamma /events so every group arrives with
    its full leg set and the event-level negRiskAugmented flag. The
    expected leg count of each group is checked against the parent
    event's full markets list, not against the legs that survived
    grouping: when an event hosts a single group, expected_legs is
    the event's full market count; when an event hosts several
    groups, each group is checked against the markets carrying its
    own group id, and any market whose group cannot be determined
    (no negRisk flag, or no negRiskMarketID) marks every group of
    that event incomplete, as does a market that carries a group id
    but is not flagged negRisk and so never entered its group.
    Best ask and depth are read from the CLOB book of each leg's
    Yes token; a failed book read is kept with its structured
    failure reason and marks the group incomplete (never an alert).
    """
    client = PolymarketClient(http)
    events = client.fetch_events(limit=limit)
    expected_by_group = {}
    event_by_group = {}
    extra_reasons_by_group = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        raw_markets = event.get("markets") or []
        dict_markets = [m for m in raw_markets if isinstance(m, dict)]
        gids_in_event = []
        for market in dict_markets:
            gid = market.get("negRiskMarketID")
            if gid and gid not in gids_in_event:
                gids_in_event.append(gid)
        if not gids_in_event:
            continue
        for gid in gids_in_event:
            event_by_group.setdefault(gid, event)
        if len(gids_in_event) == 1:
            expected_by_group[gids_in_event[0]] = \
                expected_by_group.get(gids_in_event[0], 0) \
                + len(raw_markets)
        else:
            for gid in gids_in_event:
                expected_by_group[gid] = \
                    expected_by_group.get(gid, 0) + sum(
                        1 for m in dict_markets
                        if m.get("negRiskMarketID") == gid)
        for market in raw_markets:
            if not isinstance(market, dict):
                for gid in gids_in_event:
                    extra_reasons_by_group.setdefault(gid, []).append(
                        "unattributed_market: non-object market entry "
                        "in event %s" % event.get("id"))
                continue
            gid = market.get("negRiskMarketID")
            if gid:
                if market.get("negRisk") is not True:
                    extra_reasons_by_group.setdefault(gid, []).append(
                        "market_not_in_group: market %s carries group "
                        "id but negRisk is not true" % market.get("id"))
            else:
                missing = []
                if market.get("negRisk") is not True:
                    missing.append("negRisk")
                missing.append("negRiskMarketID")
                for group_gid in gids_in_event:
                    extra_reasons_by_group.setdefault(
                        group_gid, []).append(
                        "unattributed_market: market %s missing %s"
                        % (market.get("id"), "/".join(missing)))
    markets = flatten_event_markets(events)
    groups = group_legs(markets)
    results = []
    for gid in sorted(groups):
        legs = groups[gid]
        books_by_token = {}
        failures_by_token = {}
        for leg in legs:
            try:
                yes_token = yes_token_id(leg)
            except NormalizeError:
                continue
            if not yes_token or yes_token in books_by_token \
                    or yes_token in failures_by_token:
                continue
            try:
                books_by_token[yes_token] = client.fetch_book(yes_token)
            except NormalizeError as exc:
                failures_by_token[yes_token] = {
                    "status_code": exc.status_code,
                    "error_type": exc.error_type,
                }
        results.append(analyze_group(
            gid, legs, books_by_token,
            threshold=threshold,
            expected_legs=expected_by_group.get(gid),
            event=event_by_group.get(gid),
            extra_reasons=extra_reasons_by_group.get(gid),
            failures_by_token=failures_by_token))
    by_state = {"open": 0, "closed": 0, "unknown": 0}
    for result in results:
        state = result["group_state"]
        by_state[state] = by_state.get(state, 0) + 1
    return {
        "events_scanned": len(events),
        "markets_scanned": len(markets),
        "groups_found": len(results),
        "alerts": sum(1 for r in results if r["alert"]),
        "group_distribution": {
            "by_state": by_state,
            "open": by_state.get("open", 0),
            "closed": by_state.get("closed", 0),
            "unknown": by_state.get("unknown", 0),
            "complete_false": sum(1 for r in results
                                  if not r["complete"]),
            "fee_known_false": sum(1 for r in results
                                   if not r["fee_known"]),
        },
        "groups": results,
    }
