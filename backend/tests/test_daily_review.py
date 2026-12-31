"""Daily review: rules are replayed on new games with the odds the live picks saw."""
import datetime as dt

import pytest

from courtside.models import InjuryReport, OddsSnapshot, PlayerGameStat
from courtside.services import digest, scheduler
from courtside.services.daily_review import _low, daily_review, review_lines

from .conftest import add_today_game, make_league


@pytest.fixture
def finished(session):
    today = scheduler.today_et()
    make_league(session, days=4, today=today)
    g = add_today_game(session, today)
    g.status, g.box_loaded = "STATUS_FINAL", True
    session.add(PlayerGameStat(game_id=g.id, player_id="100", team_id="1", opponent_id="2", game_date=today,
                               is_home=True, minutes=30, pts=25))

    def pull(minutes, fanduel_over):
        for book, over, under in (("fanduel", fanduel_over, -140), ("draftkings", -110, -110), ("betmgm", -110, -110)):
            session.add(OddsSnapshot(game_id=g.id, player_id="100", player_name_raw="x", market="pts", book=book,
                                     line=20.5, over_price=over, under_price=under, source="t",
                                     fetched_at=g.start_time - dt.timedelta(minutes=minutes)))
        session.flush()
    return session, g, pull


def test_scores_the_pick_pull_and_uses_the_later_pull_as_the_close(finished):
    s, g, pull = finished
    pull(600, 300)  # morning odds must be ignored
    pull(60, 110)
    pull(15, 100)
    v = daily_review(s, since=g.game_date)["value"]
    assert (v["n"], v["wins"], v["units"], v["close_measured"], v["beat_close"]) == (1, 1, 1.1, 1, 1)
    assert v["ready"] is False


def test_rules_differ_and_old_games_are_left_out(finished):
    s, g, pull = finished
    pull(60, 110)
    r = daily_review(s, since=g.game_date)
    assert r["value_1pct"]["n"] == 1 and r["value_3books"]["n"] == 0  # only two other books here
    assert daily_review(s, since=g.game_date + dt.timedelta(days=1))["value"]["n"] == 0


def test_no_pick_time_odds_means_no_result(finished):
    s, g, pull = finished
    pull(600, 110)
    r = daily_review(s, since=g.game_date)
    assert r["value"]["n"] == 0 and review_lines(r) == []


def test_questionable_players_are_skipped_like_the_live_picks(finished):
    s, g, pull = finished
    pull(60, 110)
    s.add(InjuryReport(player_id="100", player_name="x", team_id="1", status="Day-To-Day", source="t",
                       fetched_at=g.start_time - dt.timedelta(minutes=61)))
    s.flush()
    assert daily_review(s, since=g.game_date)["value"]["n"] == 0


def test_ready_needs_more_than_a_coin_flip():
    assert _low(5, 6) < 0.5 < _low(120, 200)


def test_failed_morning_run_sends_no_digest_so_it_is_tried_again(session, monkeypatch):
    sent = []
    monkeypatch.setattr(digest, "send_digest", lambda *a: sent.append(a))
    monkeypatch.setattr(scheduler, "run_analysis", lambda **_: {"error": "dns"})
    scheduler.morning_job()
    assert not sent
    monkeypatch.setattr(scheduler, "run_analysis", lambda **_: {"run_id": 1})
    scheduler.morning_job()
    assert len(sent) == 1
