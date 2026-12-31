"""Picks that come from the betting market itself, not from the projection model.

* PICK_STRATEGY=likely: the players most likely to win in each game, using every book's line and price,
  plus every price mistake, marked as best value.
* PICK_STRATEGY=price: a book paying more than the other books' own prices say is fair.

The price rule is locked while it is being proven on new games (see
docs/superpowers/specs/2026-12-29-price-picks-design.md). The projection model plays no part in it.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, replace
from statistics import NormalDist
from typing import Any, Iterable

from ..odds_math import american_to_decimal, no_vig_two_way

MIN_OTHER_BOOKS = 2
MIN_PRICE_EV = 0.0
PICKS_PER_GAME = 2
MIN_BOOKS_LIKELY = 3
# Spread of actual points around the line, fitted on games from 2026-11-04 to 2026-11-27.
PTS_SD_BASE, PTS_SD_PER_POINT = 3.91, 0.162
MARKET_STRATEGIES = {"price", "likely"}
TRIAL_PICKS = 200  # graded picks to collect on paper before trusting the rule


@dataclass(frozen=True)
class PricePick:
    snapshot: Any
    side: str
    price: int
    fair_prob: float  # mean no-vig probability of the other books at the same line
    ev: float
    other_books: int
    strategies: tuple[str, ...] = ("price",)


def pick_strategies(pred) -> list[str]:
    """Why a stored pick was chosen: ["price"], ["likely"] or both. Empty for model picks."""
    return (pred.data_quality or {}).get("strategies", [])


def find_likely_picks(snaps: Iterable, now: dt.datetime, max_age_min: float) -> dict[tuple, PricePick]:
    """(game, player, market) -> the side and quote most likely to win.

    Each book's line and no-vig price imply an expected point total. Their average gives the chance
    of winning at any one book's line, so a book with an easier line ranks higher."""
    by_player: dict[tuple, list] = defaultdict(list)
    for sn in snaps:
        fresh = (now - sn.fetched_at).total_seconds() / 60 <= max_age_min
        if sn.market == "pts" and fresh and sn.over_price is not None and sn.under_price is not None:
            by_player[(sn.game_id, sn.player_id, sn.market)].append(sn)
    norm, out = NormalDist(), {}
    for key, quotes in by_player.items():
        if len({sn.book for sn in quotes}) < MIN_BOOKS_LIKELY:
            continue
        sds = [PTS_SD_BASE + PTS_SD_PER_POINT * sn.line for sn in quotes]
        expected = sum(sn.line + sd * norm.inv_cdf(no_vig_two_way(sn.over_price, sn.under_price)[0])
                       for sn, sd in zip(quotes, sds)) / len(quotes)
        options = []
        for sn, sd in zip(quotes, sds):
            p_over = norm.cdf((expected - sn.line) / sd)
            for side, price, p in (("over", sn.over_price, p_over), ("under", sn.under_price, 1 - p_over)):
                options.append(PricePick(sn, side, price, p, p * american_to_decimal(price) - 1, len(quotes), ("likely",)))
        out[key] = max(options, key=lambda o: (round(o.fair_prob, 6), o.ev))
    return out


def likely_plus_value(likely: dict[tuple, PricePick], value: dict[tuple, PricePick],
                      already: dict[str, int]) -> dict[tuple, PricePick]:
    """The likeliest picks per game plus every price mistake. Never both sides of one player."""
    agree = {k: v for k, v in likely.items() if k not in value or value[k].side == v.side}
    top = top_per_game(agree, already)
    both = {k: replace(v, strategies=("price", "likely")) if k in top else v for k, v in value.items()}
    return {**top, **both}


def top_per_game(picks: dict[tuple, PricePick], already: dict[str, int]) -> dict[tuple, PricePick]:
    """Keep the likeliest picks in each game, counting ones already sent for it."""
    used, out = defaultdict(int, already), {}
    for key, p in sorted(picks.items(), key=lambda kv: (-kv[1].fair_prob, -kv[1].ev)):
        if used[key[0]] < PICKS_PER_GAME:
            used[key[0]] += 1
            out[key] = p
    return out


def find_price_picks(snaps: Iterable, now: dt.datetime, max_age_min: float,
                     min_ev: float = MIN_PRICE_EV, min_others: int = MIN_OTHER_BOOKS) -> dict[tuple, PricePick]:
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
            if len(others) < min_others:
                continue
            fair_over = sum(others) / len(others)
            for side, price, fair in (("over", sn.over_price, fair_over), ("under", sn.under_price, 1 - fair_over)):
                ev = fair * american_to_decimal(price) - 1
                if ev < min_ev - 1e-12:
                    continue
                if key[:3] not in best or ev > best[key[:3]].ev:
                    best[key[:3]] = PricePick(sn, side, price, fair, ev, len(others))
    return best
