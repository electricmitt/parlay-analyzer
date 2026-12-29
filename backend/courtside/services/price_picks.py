"""Price-mistake picks: a book paying more than the other books' own prices say is fair.

The rule is locked while it is being proven on new games (see
docs/superpowers/specs/2026-12-29-price-picks-design.md). The projection model plays no part in it.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from ..odds_math import american_to_decimal, no_vig_two_way

MIN_OTHER_BOOKS = 2
MIN_PRICE_EV = 0.0
TRIAL_PICKS = 200  # graded picks to collect on paper before trusting the rule


@dataclass(frozen=True)
class PricePick:
    snapshot: Any
    side: str
    price: int
    fair_prob: float  # mean no-vig probability of the other books at the same line
    ev: float
    other_books: int


def is_price_pick(pred) -> bool:
    return (pred.data_quality or {}).get("strategy") == "price"


def find_price_picks(snaps: Iterable, now: dt.datetime, max_age_min: float) -> dict[tuple, PricePick]:
    """(game, player, market) -> the single best price mistake. Expects one quote per book and prop."""
    by_line: dict[tuple, list] = defaultdict(list)
    for sn in snaps:
        if sn.over_price is None or sn.under_price is None:
            continue
        if (now - sn.fetched_at).total_seconds() / 60 > max_age_min:
            continue
        by_line[(sn.game_id, sn.player_id, sn.market, sn.line)].append(sn)
    best: dict[tuple, PricePick] = {}
    for key, quotes in by_line.items():
        overs = {sn.book: no_vig_two_way(sn.over_price, sn.under_price)[0] for sn in quotes}
        for sn in quotes:
            others = [p for book, p in overs.items() if book != sn.book]
            if len(others) < MIN_OTHER_BOOKS:
                continue
            fair_over = sum(others) / len(others)
            for side, price, fair in (("over", sn.over_price, fair_over), ("under", sn.under_price, 1 - fair_over)):
                ev = fair * american_to_decimal(price) - 1
                if ev < MIN_PRICE_EV - 1e-12:
                    continue
                if key[:3] not in best or ev > best[key[:3]].ev:
                    best[key[:3]] = PricePick(sn, side, price, fair, ev, len(others))
    return best
