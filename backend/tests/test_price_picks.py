"""Price-mistake picks: the rule, publishing, alerts, closing comparison, retries and late grading."""
import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from courtside.config import get_settings
from courtside.models import AnalysisRun, Game, Notification, PlayerGameStat, Prediction, utcnow
from courtside.odds_math import american_to_decimal, lowest_fair_price
from courtside.services import notify as notify_mod
from courtside.services import orchestrator, scheduler
from courtside.services.analysis import analyze_day
from courtside.services.digest import build_digest, send_pick_alert
from courtside.services.grading import grade_games
from courtside.services.ingest import et_date
from courtside.services.performance import beat_close, performance_report
from courtside.services.price_picks import PricePick, find_likely_picks, find_price_picks, likely_plus_value

from .conftest import add_injury_snapshot, add_odds, add_production_model, add_today_game, make_league


def q(book, over, under, line=20.5, player="100", age_min=0):
    return SimpleNamespace(id=f"{book}{player}{line}", game_id="g", player_id=player, market="pts", book=book, line=line,
                           over_price=over, under_price=under, fetched_at=utcnow() - dt.timedelta(minutes=age_min))


# ------------------------------------------------------------------ the rule
def test_picks_the_book_that_pays_more_than_the_others_fair_price():
    picks = find_price_picks([q("a", 110, -140), q("b", -110, -110), q("c", -110, -110)], utcnow(), 45)
    p = picks[("g", "100", "pts")]
    assert (p.snapshot.book, p.side, p.other_books) == ("a", "over", 2)
    assert p.fair_prob == pytest.approx(0.5) and p.ev == pytest.approx(0.05)


@pytest.mark.parametrize("quotes", [
    [q("a", 110, -140), q("b", -110, -110)],                                   # only one other book
    [q("a", 110, -140), q("b", -110, -110), q("c", -110, -110, line=21.5)],    # different line
    [q("a", 110, -140), q("b", -110, -110), q("c", -110, None)],               # one-sided quote
    [q("a", 110, -140), q("b", -110, -110), q("c", -110, -110, age_min=90)],   # stale comparison
    [q("a", -110, -110), q("b", -110, -110), q("c", -110, -110)],              # nobody is off
])
def test_no_pick_without_a_real_comparison(quotes):
    assert find_price_picks(quotes, utcnow(), 45) == {}


def test_one_pick_per_player():
    quotes = [q("a", 110, -140), q("b", 105, -130), q("c", -115, -105), q("d", -115, -105)]
    picks = find_price_picks(quotes, utcnow(), 45)
    assert len(picks) == 1 and picks[("g", "100", "pts")].snapshot.book == "a"


@pytest.mark.parametrize("p", [0.5, 0.52, 0.48, 0.61, 0.333, 0.4999])
def test_lowest_fair_price_is_the_last_price_that_does_not_lose(p):
    a = lowest_fair_price(p)
    assert p * american_to_decimal(a) >= 1 - 1e-9
    worse = a - 1 if a != 100 else -101
    assert p * american_to_decimal(worse) < 1


# ------------------------------------------------------------------ pipeline
@pytest.fixture
def slate(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "pick_strategy", "price")
    today = et_date(utcnow())
    make_league(session, days=40, today=today)
    g = add_today_game(session, today, hours_from_now=1)
    mv = add_production_model(session)
    add_injury_snapshot(session)

    def run(**kw):
        r = AnalysisRun(run_type="test", target_date=today)
        session.add(r)
        session.flush()
        return analyze_day(session, today, r, mv, **kw)
    return SimpleNamespace(s=session, g=g, today=today, run=run)


def _mistake(sl, line=40.5):  # a line far from the projection: the model must not matter
    add_odds(sl.s, sl.g.id, "100", line, 110, -140, book="fanduel")
    add_odds(sl.s, sl.g.id, "100", line, -110, -110, book="draftkings")
    add_odds(sl.s, sl.g.id, "100", line, -110, -110, book="betmgm")


def _published(s):
    return s.execute(select(Prediction).where(Prediction.published.is_(True))).scalars().all()


def test_publishes_price_pick_even_if_the_model_disagrees(slate):
    _mistake(slate)
    assert slate.run()["recommended"] == 1
    p, = _published(slate.s)
    assert (p.book, p.side, p.price, p.status) == ("fanduel", "over", 110, "active")
    assert p.model_prob == pytest.approx(0.5) and p.ev == pytest.approx(0.05)
    assert p.data_quality["strategies"] == ["price"] and p.data_quality["min_price"] == 100


def test_model_edges_alone_are_not_published(slate):
    add_odds(slate.s, slate.g.id, "100", 20.5, 105, -125)
    add_odds(slate.s, slate.g.id, "100", 20.5, -115, -105, book="draftkings")
    slate.run()
    assert not _published(slate.s)
    assert not any(p.eligible for p in slate.s.execute(select(Prediction)).scalars())


@pytest.mark.parametrize("status", ["Questionable", "Out"])
def test_injured_player_is_not_picked(slate, status):
    add_injury_snapshot(slate.s, [("100", status)])
    _mistake(slate)
    slate.run()
    assert not _published(slate.s)


def test_price_move_keeps_the_pick_and_does_not_repeat_it(slate):
    _mistake(slate)
    slate.run()
    for b in ("fanduel", "draftkings", "betmgm"):
        add_odds(slate.s, slate.g.id, "100", 40.5, -110, -110, book=b)
    res = slate.run()
    p, = _published(slate.s)
    assert p.status == "active" and res["withdrawn"] == 0
    _mistake(slate)
    slate.run()
    assert len(_published(slate.s)) == 1


def test_injury_after_publishing_withdraws(slate):
    _mistake(slate)
    slate.run()
    add_injury_snapshot(slate.s, [("100", "Questionable")])
    assert slate.run()["withdrawn"] == 1
    assert _published(slate.s)[0].status == "withdrawn"


def test_closing_run_publishes_nothing(slate):
    _mistake(slate)
    slate.run(publish_game_ids=set())
    assert not _published(slate.s)


# ------------------------------------------------------------------ likeliest winners per game
@pytest.fixture
def likely(slate, monkeypatch):
    monkeypatch.setattr(get_settings(), "pick_strategy", "likely")
    return slate


def _three_books(sl, player, over, under, line=20.5):
    for b in ("fanduel", "draftkings", "betmgm"):
        add_odds(sl.s, sl.g.id, player, line, over, under, book=b)


def test_likely_uses_the_easiest_line_across_books():
    p = find_likely_picks([q("a", -110, -110), q("b", -110, -110), q("c", -110, -110, line=18.5)], utcnow(), 45)
    best = p[("g", "100", "pts")]
    assert (best.snapshot.book, best.side) == ("c", "over") and best.fair_prob > 0.5


def test_likely_needs_three_fresh_books():
    assert find_likely_picks([q("a", -150, 120), q("b", -150, 120), q("c", -150, 120, age_min=90)], utcnow(), 45) == {}


def test_likely_sends_the_two_best_players_once(likely):
    for player, over, under in (("100", -115, -105), ("101", -160, 130), ("102", 130, -160), ("200", -110, -110)):
        _three_books(likely, player, over, under)
    assert likely.run()["recommended"] == 2
    assert {(p.player_id, p.side) for p in _published(likely.s)} == {("101", "over"), ("102", "under")}
    likely.run()
    assert len(_published(likely.s)) == 2  # a second run must not add the next-best players


def test_likely_skips_injured_players_for_the_next_best(likely):
    add_injury_snapshot(likely.s, [("101", "Questionable")])
    for player, over, under in (("100", -115, -105), ("101", -160, 130), ("102", 130, -160)):
        _three_books(likely, player, over, under)
    likely.run()
    assert {p.player_id for p in _published(likely.s)} == {"100", "102"}


def test_likely_alert_shows_chance_and_price(likely):
    _three_books(likely, "101", -160, 130)
    likely.run()
    send_pick_alert(likely.s, 1, [likely.g.id])
    body = likely.s.execute(select(Notification).where(Notification.kind == "digest")).scalars().one().body
    assert "• Test Player 101 OVER 20.5 points\n    59% · " in body and " -160" in body and "⭐ =" not in body


def test_price_mistake_is_added_to_the_two_likeliest_and_marked(likely):
    for player, over, under in (("101", -160, 130), ("102", 130, -160)):
        _three_books(likely, player, over, under)
    _mistake(likely, line=20.5)  # player 100: about 50% to win, so never among the likeliest
    assert likely.run()["recommended"] == 3
    got = {p.player_id: p.data_quality["strategies"] for p in _published(likely.s)}
    assert got == {"100": ["price"], "101": ["likely"], "102": ["likely"]}
    send_pick_alert(likely.s, 1, [likely.g.id])
    n = likely.s.execute(select(Notification).where(Notification.kind == "digest")).scalars().one()
    assert n.title == "3 picks · 1 best value ⭐" and n.body.count("🏀") == 1
    assert n.body.split("\n")[1].startswith("⭐ Test Player 100 OVER 20.5")
    assert "⭐ Best value: 0-0" in n.body and "• Likeliest: 0-0" in n.body
    likely.run()
    assert len(_published(likely.s)) == 3


def test_a_pick_that_is_both_counts_once_and_in_both_records(likely):
    for book, over, under in (("fanduel", -105, -115), ("draftkings", -130, 105), ("betmgm", -130, 105)):
        add_odds(likely.s, likely.g.id, "100", 20.5, over, under, book=book)
    likely.run()
    p, = _published(likely.s)
    assert p.data_quality["strategies"] == ["price", "likely"] and p.side == "over"
    _finish(likely, 50)
    assert [performance_report(likely.s, k)["overall"]["n"] for k in ("price", "likely")] == [1, 1]


def test_never_both_sides_of_one_player():
    def pick(side, kind):
        return PricePick(SimpleNamespace(id=1), side, 100, 0.55, 0.01, 3, (kind,))
    a, b = ("g", "1", "pts"), ("g", "2", "pts")
    out = likely_plus_value({a: pick("over", "likely"), b: pick("over", "likely")}, {a: pick("under", "price")}, {})
    assert (out[a].side, out[a].strategies, out[b].strategies) == ("under", ("price",), ("likely",))


# ------------------------------------------------------------------ alerts and scorekeeping
def test_alert_shows_price_floor_and_paper_status(slate, monkeypatch):
    _mistake(slate)
    slate.run()
    send_pick_alert(slate.s, 1, [slate.g.id])
    n = slate.s.execute(select(Notification).where(Notification.kind == "digest")).scalars().one()
    assert "⭐ Test Player 100 OVER 40.5 points\n    50% · FanDuel +110 (take +100 or better)" in n.body
    assert n.title == "1 pick · 1 best value ⭐" and "0 of 200" in n.body


def test_alert_says_when_there_is_nothing(slate):
    send_pick_alert(slate.s, 1, [slate.g.id])
    n = slate.s.execute(select(Notification).where(Notification.kind == "digest")).scalars().one()
    assert "No price mistakes" in n.body and n.title == "No picks"


def test_morning_digest_says_when_picks_arrive(slate):
    _, body = build_digest(slate.s, slate.today, "morning")
    assert "about an hour before each game" in body


def _finish(sl, pts):
    sl.g.status, sl.g.box_loaded, sl.g.home_score, sl.g.away_score = "STATUS_FINAL", True, 100, 99
    sl.s.add(PlayerGameStat(game_id=sl.g.id, player_id="100", team_id="1", opponent_id="2", game_date=sl.g.game_date,
                            is_home=True, minutes=35, pts=pts, fga=18, fgm=9, pf=1))
    sl.s.flush()
    grade_games(sl.s, [sl.g])


def test_no_later_quote_means_no_closing_comparison(slate):
    _mistake(slate)
    slate.run()
    _finish(slate, 50)
    p, = _published(slate.s)
    assert p.result == "win" and p.closing_price is None and beat_close(p) is None


def test_later_quote_is_compared_and_reported_separately(slate):
    _mistake(slate)
    slate.run()
    add_odds(slate.s, slate.g.id, "100", 40.5, -105, -115, book="fanduel")
    _finish(slate, 50)
    p, = _published(slate.s)
    assert p.closing_price == -105 and beat_close(p) is True
    o = performance_report(slate.s, "price")["overall"]
    assert (o["n"], o["wins"], o["close_measured"], o["beat_close_rate"]) == (1, 1, 1, 1.0)


@pytest.mark.parametrize("side,close_line,expected", [("over", 21.5, True), ("over", 19.5, False), ("under", 19.5, True)])
def test_line_moves_count_as_beating_the_close(side, close_line, expected):
    assert beat_close(SimpleNamespace(side=side, line=20.5, price=100, closing_line=close_line, closing_price=-110)) is expected


# ------------------------------------------------------------------ telegram retries
@pytest.fixture
def telegram(monkeypatch):
    st, state = get_settings(), SimpleNamespace(up=False, sent=[])
    monkeypatch.setattr(st, "telegram_bot_token", "t")
    monkeypatch.setattr(st, "telegram_chat_id", "1")
    monkeypatch.setattr(st, "discord_webhook_url", None)
    monkeypatch.setattr(notify_mod, "send_telegram", lambda t: state.up and (state.sent.append(t) or True))
    return state


def test_failed_message_is_retried_once_telegram_is_back(session, telegram):
    n = notify_mod.notify(session, "k", "digest", "T", "B")
    assert notify_mod.retry_failed(session) == 0 and n.delivered["telegram"] is False
    telegram.up = True
    assert notify_mod.retry_failed(session) == 1 and n.delivered["telegram"] is True
    assert notify_mod.retry_failed(session) == 0 and len(telegram.sent) == 1


def test_telegram_text_is_escaped_and_only_games_are_bold():
    assert notify_mod.to_html("🏀 A @ B\n• X <3 & Y") == "<b>🏀 A @ B</b>\n• X &lt;3 &amp; Y"


def test_expired_and_pre_existing_failures_are_not_resent(session, telegram):
    notify_mod.notify(session, "late", "digest", "T", "B", retry_until=utcnow() - dt.timedelta(minutes=1))
    session.add(Notification(dedupe_key="old", kind="digest", title="T", body="B", delivered={"telegram": False}))
    session.flush()
    telegram.up = True
    assert notify_mod.retry_failed(session) == 0 and not telegram.sent


# ------------------------------------------------------------------ scheduling
def _tick(session, monkeypatch, minutes, result):
    calls = []
    g = session.get(Game, "today1") or add_today_game(session, et_date(utcnow()))
    g.start_time = utcnow() + dt.timedelta(minutes=minutes)
    g.game_date = scheduler.today_et()
    session.commit()
    monkeypatch.setattr(scheduler, "run_analysis", lambda **kw: calls.append(kw) or result)
    monkeypatch.setattr("courtside.services.digest.send_pick_alert", lambda *a, **k: None)
    scheduler.pregame_tick()
    return calls


OK = {"run_id": 1, "steps": {"odds": {"events": 1, "failed_events": 0}}}


@pytest.fixture
def league(session):
    make_league(session, days=4)
    session.commit()
    return session


def test_pick_run_then_close_run(league, monkeypatch):
    monkeypatch.setattr(get_settings(), "pick_strategy", "price")
    assert _tick(league, monkeypatch, 62, OK)[0]["publish_game_ids"] == ["today1"]
    assert _tick(league, monkeypatch, 57, OK) == []                               # already done
    assert _tick(league, monkeypatch, 15, OK)[0]["publish_game_ids"] == []        # closing price only
    assert _tick(league, monkeypatch, 90, OK) == []


@pytest.mark.parametrize("bad", [{"run_id": 1, "error": "dns", "steps": {}},
                                 {"run_id": 1, "steps": {"odds": "error: dns"}},
                                 {"run_id": 1, "steps": {"odds": {"events": 0, "failed_events": 1}}}])
def test_failed_pick_run_is_tried_again(league, monkeypatch, bad):
    monkeypatch.setattr(get_settings(), "pick_strategy", "price")
    assert len(_tick(league, monkeypatch, 60, bad)) == 1
    assert len(_tick(league, monkeypatch, 55, OK)) == 1


def test_grading_goes_back_for_older_open_games(league, monkeypatch):
    old = league.execute(select(Game).order_by(Game.game_date)).scalars().first()
    mv = add_production_model(league)
    league.add(Prediction(game_id=old.id, player_id="100", market="pts", side="over", line=5.5, book="fanduel", price=100,
                          model_version_id=mv.id, proj_mean=1, proj_p10=1, proj_p50=1, proj_p90=1, proj_minutes=1,
                          model_prob=.5, implied_prob=.5, fair_odds=100, ev=0, kelly_stake=0, eligible=True, reasons=[],
                          factors=[], risks=[], data_quality={}, record_type="published", published=True))
    league.commit()
    monkeypatch.setattr(orchestrator, "ESPNClient", lambda: None)
    monkeypatch.setattr(orchestrator, "ingest_schedule",
                        lambda s, d, e: list(s.execute(select(Game).where(Game.game_date == d)).scalars()))
    monkeypatch.setattr(orchestrator, "ingest_box_scores", lambda *a: {})
    orchestrator.run_grading()
    league.expire_all()
    assert league.execute(select(Prediction.result)).scalar() is not None
