# Price-mistake picks: design

> **Update 2026-12-29:** the owner chose the 2 likeliest winners per game (`PICK_STRATEGY=likely`) as the
> main picks. Price mistakes found by the rule below are sent too, marked "best value" and scored separately. Timing, alerts, retries and scorekeeping below still apply. `PICK_STRATEGY=price` sends only these.

**Why:** From 2026-11-04 to 2026-12-28 the model's published picks went 112-113 (-5.4u) and the model
added nothing to the market price. Betting only prices that beat the other books went 133-107 (+24.7u)
on the same stored odds. About 20 rules were compared and the prices themselves imply only ~1% edge,
so this must be proven on new games before real money is used.

**Rule (locked for the first 200 graded picks)**
- Fair probability = mean no-vig probability of the *other* books quoting both sides at the same line.
- At least 2 other books. Expected value at the offered price >= 0. Quotes no older than MAX_ODDS_AGE_MIN.
- One pick per player: the highest expected value. Injury report must be fresh and the player not
  out, doubtful, suspended, questionable or day-to-day.
- The projection model is stored as background information and does not choose picks.

**Timing (same credit cost as before: 2 pulls per game)**
- 20-65 min before each tip: pull odds, publish picks, send them. Retries every 5 min if the feed is down.
- 3-17 min before tip: pull odds again to record the closing price. Publishes nothing.
- A published pick is withdrawn only for player availability, never because the price moved.

**Alerts:** book, price, lowest price still worth taking, paper-tracking progress. Failed Telegram
messages retry every 5 min until they are no longer useful (tip-off for picks, 12 h for others).

**Scorekeeping:** `price` record type kept apart from older picks. Closing comparison counts only when
a later quote exists. Grading also covers older games that still have open predictions (last 30 days).

**Approaches considered:** (1) price rule replaces model picks: chosen. (2) Require model agreement:
rejected, the model's best weight was slightly negative. (3) Tune the model first: slower, no evidence yet.

**Non-goals:** placing bets, changing the model, moving the worker to another machine.
