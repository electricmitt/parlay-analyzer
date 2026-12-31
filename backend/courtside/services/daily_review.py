"""Daily learning: replay a fixed list of pick rules on new games only, and compare them.

Games before TRIAL_START were used to choose the rules, so they are never counted here. Each rule sees
exactly what the live picks saw: the odds pulled 20-65 minutes before tip. Nothing switches by itself;
a rule is only flagged for a human decision, because the best of several rules often got there by luck.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Game, InjuryReport, OddsSnapshot, PlayerGameStat
from ..odds_math import profit_units
from .analysis import availability_reasons
from .grading import settle_one
from .performance import beat_close
from .price_picks import TRIAL_PICKS, find_likely_picks, find_price_picks, top_per_game

TRIAL_START = dt.date(2026, 12, 29)

# name -> (label, rule). Add rules sparingly: every extra one makes a lucky winner more likely.
RULES = {
    "value": ("Best value", lambda q, now, age: find_price_picks(q, now, age)),
    "value_1pct": ("Best value, edge 1%+", lambda q, now, age: find_price_picks(q, now, age, min_ev=0.01)),
    "value_3books": ("Best value, 3+ other books", lambda q, now, age: find_price_picks(q, now, age, min_others=3)),
    "likely": ("Likeliest 2", lambda q, now, age: top_per_game(find_likely_picks(q, now, age), {})),
    "likely_fair": ("Likeliest 2, fair price only", lambda q, now, age: top_per_game(
        {k: p for k, p in find_likely_picks(q, now, age).items() if p.ev >= 0}, {})),
}


def _low(hits: int, n: int) -> float:
    """Lower end of the 95% Wilson interval for a share."""
    if not n:
        return 0.0
    p, z = hits / n, 1.96
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def _pulls(snaps: list[OddsSnapshot], start: dt.datetime) -> tuple[list[OddsSnapshot], list[OddsSnapshot]]:
    """(quotes from the pick pull, quotes from the last later pull before tip)."""
    by_time = defaultdict(list)
    for sn in snaps:
        if sn.fetched_at < start:
            by_time[sn.fetched_at].append(sn)
    picks = [t for t in sorted(by_time) if 20 <= (start - t).total_seconds() / 60 <= 66]
    if not picks:
        return [], []
    later = [t for t in sorted(by_time) if t > picks[0]]
    return by_time[picks[0]], by_time[later[-1]] if later else []


def _unavailable(s: Session, at: dt.datetime) -> set[str]:
    """Players the live picks would have skipped, from the injury report in force at `at`."""
    last = s.execute(select(InjuryReport.fetched_at).where(InjuryReport.fetched_at <= at)
                     .order_by(InjuryReport.fetched_at.desc()).limit(1)).scalar()
    if last is None:
        return set()
    rows = s.execute(select(InjuryReport).where(InjuryReport.fetched_at == last)).scalars()
    return {r.player_id for r in rows if availability_reasons(r, True)}


def daily_review(s: Session, since: dt.date = TRIAL_START) -> dict[str, dict]:
    games = s.execute(select(Game).where(Game.game_date >= since, Game.status == "STATUS_FINAL",
                                         Game.box_loaded.is_(True))).scalars().all()
    ids = [g.id for g in games]
    odds, stats = defaultdict(list), {}
    for sn in s.execute(select(OddsSnapshot).where(OddsSnapshot.game_id.in_(ids),
                                                   OddsSnapshot.player_id.is_not(None))).scalars():
        odds[sn.game_id].append(sn)
    for r in s.execute(select(PlayerGameStat).where(PlayerGameStat.game_id.in_(ids))).scalars():
        stats[(r.game_id, r.player_id)] = r
    age = get_settings().max_odds_age_min
    out = {k: {"label": label, "n": 0, "wins": 0, "losses": 0, "units": 0.0, "close_measured": 0, "beat_close": 0}
           for k, (label, _) in RULES.items()}
    for g in games:
        quotes, closing = _pulls(odds[g.id], g.start_time)
        if not quotes:
            continue
        skip = _unavailable(s, quotes[0].fetched_at)
        quotes = [q for q in quotes if q.player_id not in skip]
        if not quotes:
            continue
        close = {(c.player_id, c.market, c.book): c for c in closing}
        for name, (_, rule) in RULES.items():
            for (_, pid, market), pick in rule(quotes, quotes[0].fetched_at, age).items():
                sn = pick.snapshot
                bet = SimpleNamespace(market=market, side=pick.side, line=sn.line, price=pick.price,
                                      closing_line=None, closing_price=None)
                result = settle_one(bet, stats.get((g.id, pid)))[0]
                if result == "void":
                    continue
                b = out[name]
                b["n"] += 1
                b["wins"] += result == "win"
                b["losses"] += result == "loss"
                b["units"] += profit_units(result, pick.price)
                c = close.get((pid, market, sn.book))
                if c is not None:
                    bet.closing_line = c.line
                    bet.closing_price = c.over_price if pick.side == "over" else c.under_price
                moved = beat_close(bet)
                if moved is not None:
                    b["close_measured"] += 1
                    b["beat_close"] += moved
    for b in out.values():
        b["units"] = round(b["units"], 2)
        # Enough new picks, making money, and reliably ahead of the closing price.
        b["ready"] = (b["n"] >= TRIAL_PICKS and b["units"] > 0
                      and _low(b["beat_close"], b["close_measured"]) > 0.5)
    return out


def review_lines(review: dict[str, dict]) -> list[str]:
    if not any(b["n"] for b in review.values()):
        return []
    lines = ["Rules being tested (new games only)"]
    for b in review.values():
        beat = f", beat close {b['beat_close']}/{b['close_measured']}" if b["close_measured"] else ""
        lines.append(f"• {b['label']}: {b['wins']}-{b['losses']}, {b['units']:+.1f}u{beat}")
    ready = [b["label"] for b in review.values() if b["ready"]]
    lines.append(f"Ready for your decision: {', '.join(ready)}" if ready
                 else f"No rule is proven yet (needs {TRIAL_PICKS} picks).")
    return lines
