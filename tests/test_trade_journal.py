import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from worker import trade_journal as tj

DAY = date(2026, 12, 3)                      # a Thursday; 9:45 New York = 14:45Z


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE fills (seq INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, side TEXT, contract_id TEXT,
            contract_json TEXT, quantity INTEGER, price TEXT, fee TEXT, ts TEXT);
        CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT, type TEXT, bot_id TEXT,
            payload_json TEXT);
    """)

    def ev(ts, kind, bot, payload):
        con.execute("INSERT INTO events (recorded_at, type, bot_id, payload_json) VALUES (?,?,?,?)",
                    (ts, kind, bot, json.dumps(payload)))

    def fill(ts, bot, side, cid, sym, right, qty, price):
        c = {"underlying": sym, "right": right, "strike": "100", "id": cid}
        con.execute("INSERT INTO fills (bot_id, side, contract_id, contract_json, quantity, price, fee, ts) "
                    "VALUES (?,?,?,?,?,?,?,?)", (bot, side, cid, json.dumps(c), qty, str(price), "0", ts))

    # the day before's close, then the day: SPY and QQQ climb all morning, IWM dips at the open and then climbs too
    tape = {"SPY": (99.0, [100.0, 100.2, 100.3, 101.0, 100.9]), "QQQ": (99.0, [100.0, 100.3, 100.4, 101.2, 101.0]),
            "IWM": (200.0, [200.0, 199.0, 199.5, 201.0, 201.5])}
    times = ["14:31:05", "14:45:05", "14:53:00", "17:50:05", "20:45:05"]
    for sym, (prev, prices) in tape.items():
        ev("2026-12-02T21:00:05.000000Z", "STRATEGY_EVALUATION", f"{sym.lower()}-drive",
           {"symbol": sym, "close": str(prev), "session_open": "98"})
        for t, px in zip(times, prices):
            ev(f"2026-12-03T{t}.000000Z", "STRATEGY_EVALUATION", f"{sym.lower()}-drive",
               {"symbol": sym, "close": str(px), "session_open": str(prices[0])})
    ev("2026-12-03T14:45:06.000000Z", "SIGNAL", "spy-drive", {"direction": "CALL", "reason": "up 0.20% from the open"})
    ev("2026-12-03T14:45:07.000000Z", "SIGNAL", "iwm-drive", {"direction": "PUT", "reason": "down 0.50% from the open"})
    fill("2026-12-03T14:45:10.000000Z", "spy-drive", "BUY_TO_OPEN", "SPYC", "SPY", "C", 1, 5.0)
    fill("2026-12-03T14:45:11.000000Z", "spy-drive", "BUY_TO_OPEN", "SPYC", "SPY", "C", 1, 5.2)
    fill("2026-12-03T14:45:12.000000Z", "iwm-drive", "BUY_TO_OPEN", "IWMP", "IWM", "P", 5, 2.0)
    ev("2026-12-03T14:52:59.000000Z", "EXIT_SIGNAL", "iwm-drive", {"contract_id": "IWMP", "reason": "STOP_LOSS"})
    fill("2026-12-03T14:53:05.000000Z", "iwm-drive", "SELL_TO_CLOSE", "IWMP", "IWM", "P", 5, 1.4)
    ev("2026-12-03T17:50:04.000000Z", "EXIT_SIGNAL", "spy-drive", {"contract_id": "SPYC", "reason": "TIME_EXIT"})
    fill("2026-12-03T17:50:06.000000Z", "spy-drive", "SELL_TO_CLOSE", "SPYC", "SPY", "C", 2, 8.0)
    ev("2026-12-03T21:00:05.000000Z", "ACCOUNT_SNAPSHOT", None, {"equity": "4210.00"})
    con.commit()
    con.close()
    return path


class TradeJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _db(Path(self.tmp.name) / "paper.db")
        self.brain = Path(self.tmp.name) / "Jarvis Brain"

    def tearDown(self):
        self.tmp.cleanup()

    def day(self):
        con = tj._connect(self.db)
        try:
            return tj.load_day(con, DAY)
        finally:
            con.close()

    def test_a_day_becomes_round_trips_with_why_each_won_or_lost(self):
        d = self.day()
        spy, iwm = sorted(d["trades"], key=lambda t: t["sym"], reverse=True)
        self.assertEqual((spy["qty"], round(spy["entry"], 2), spy["pnl"]), (2, 5.1, 580.0))
        self.assertEqual((spy["exit_reason"], spy["why"], spy["with_market"]), ("TIME_EXIT", "rode", True))
        self.assertEqual((iwm["pnl"], iwm["exit_reason"], iwm["with_market"]), (-300.0, "STOP_LOSS", False))
        self.assertEqual(iwm["why"], "wrong_way")                 # IWM rose after the stop: a put kept losing
        self.assertEqual(d["kind"], "trend")
        self.assertAlmostEqual(d["tapes"]["SPY"].gap, 100 / 99 - 1)
        page = tj.day_page(d)
        self.assertIn("+$280 (1 won, 1 lost)", page)
        self.assertIn("IWM drive put (against the market) went the wrong way", page)
        self.assertIn("because it was up 0.20% from the open (with the market)", page)
        self.assertIn("Account after the close: $4,210.", page)

    def test_waits_for_the_close_then_writes_each_day_once_and_logs_it(self):
        lines = []
        state = {}
        before = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)            # 3 PM New York
        self.assertEqual(tj.catch_up(self.db, self.brain, state, now=before, log=None), [])
        self.assertFalse((self.brain / tj.FOLDER / "Trades 2026-12-03.md").exists())
        after = datetime(2026, 12, 3, 21, 20, tzinfo=timezone.utc)            # 4:20 PM New York
        log = lambda area, text, **kw: lines.append((area, text, kw["links"]))
        self.assertEqual(tj.catch_up(self.db, self.brain, state, now=after, log=log), [DAY])
        self.assertEqual(state["journal_day"], "2026-12-03")
        self.assertTrue((self.brain / tj.FOLDER / "Trades 2026-12-03.md").exists())
        lessons = (self.brain / tj.FOLDER / f"{tj.LESSONS}.md").read_text()
        self.assertIn("2 trades, 1 won (50%)", lessons)
        self.assertIn("rules don't change from this page", lessons)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0][0], "Trading")
        self.assertIn("trade journal, Thu Dec 3: +$280", lines[0][1])
        self.assertIn("Trades 2026-12-03", lines[0][2])
        self.assertEqual(tj.catch_up(self.db, self.brain, state, now=after, log=log), [])
        self.assertEqual(len(lines), 1)

    def test_a_worse_group_is_worded_as_skip_and_a_better_one_as_favour(self):
        d = self.day()
        good, bad = dict(d["trades"][0]), dict(d["trades"][1])
        days = []
        for i in range(12):
            g, b = dict(good, gap=0.01, dir=1, pct=0.5, pnl=500.0), dict(bad, gap=0.01, dir=-1, pct=-0.3, pnl=-300.0)
            days.append(dict(d, day=date(2026, 11, 16 + i % 5), trades=[g, b]))
        text = tj.lessons_page(days)
        self.assertIn("**skip trades that go against the overnight gap**", text)
        self.assertIn("**favour trades that go with the overnight gap**", text)

    def _days(self, n, good_kw=None, bad_kw=None):
        """n days, each with one winner that went with the market and one loser that went against it."""
        d = self.day()
        good, bad = sorted(d["trades"], key=lambda t: t["sym"], reverse=True)
        out = []
        for i in range(n):
            g = dict(good, gap=None, open_move=None, with_market=True, pnl=500.0, pct=0.5, **(good_kw or {}))
            b = dict(bad, gap=None, open_move=None, with_market=False, pnl=-300.0, pct=-0.3, **(bad_kw or {}))
            out.append(dict(d, day=date(2026, 11, 2) + tj.timedelta(days=i), trades=[g, b]))
        return out

    def test_a_habit_is_learned_only_from_earlier_days_then_each_trade_is_checked_against_it(self):
        days = tj.learn(self._days(6))
        self.assertEqual(days[4]["habits"], [])                       # 4 wins and 4 losses before day 5: too few
        self.assertEqual([h["value"] for h in days[5]["habits"]], ["with the market"])
        good, bad = days[5]["trades"]
        self.assertEqual((good["habit"], bad["habit"], bad["broke"]), ("followed", "broke", ["against the market"]))
        self.assertIsNone(days[4]["trades"][0]["habit"])
        page = tj.day_page(days[5])
        self.assertIn("## Habit check", page)
        self.assertIn("✓ spy-drive followed it (+$500).", page)
        self.assertIn("✗ iwm-drive broke it: went against the market (−$300).", page)
        self.assertIn("Followed: 1 trade, 1 won, +$500. Broke: 1 trade, 0 won, −$300.", page)
        self.assertIn("No winning habit learned yet", tj.day_page(days[0]))

    def test_a_learned_habit_is_kept_on_a_looser_bar_so_one_bad_day_doesnt_erase_it(self):
        t = self.day()["trades"][0]
        wins = [dict(t, gap=None, open_move=None, pnl=1.0, with_market=i < 7) for i in range(10)]     # 70% of wins
        losses = [dict(t, gap=None, open_move=None, pnl=-1.0, with_market=i < 3) for i in range(6)]   # 50% of losses
        self.assertEqual(tj.habits_from(wins + losses), [])
        self.assertEqual([h["value"] for h in tj.habits_from(wins + losses, known=("with the market",))],
                         ["with the market"])

    def test_the_playbook_and_each_bots_how_i_win_notes(self):
        days = tj.learn(self._days(6))
        page = tj.playbook_page(days)
        self.assertIn("**Go the same way as the market (most of SPY, QQQ and IWM)**: 6 of 6 winning trades", page)
        self.assertIn("| followed the habits | 1 | 1 (100%)", page)
        self.assertIn("**Would it raise the win rate?**", page)
        self.assertIn("### spy-drive", page)
        self.assertIn("what worked: bought SPY calls at 9:45 because it was up 0.20% from the open (with the market), "
                      "then rode the move to the time exit: +$500 (+50%).", page)
        self.assertIn("doesn't change what they buy", page)
        self.assertIn("## Winning days", page)
        self.assertIn("6 of 6 trading days so far. On them, 6 of 12 trades went with the market and 6 won.", page)
        self.assertEqual(page.count("- What worked: spy-drive bought SPY calls"), 6)
        book = tj.bot_notes(days)
        self.assertEqual(book["habits"], ["go the same way as the market (most of SPY, QQQ and IWM)"])
        self.assertEqual(book["habit_check"]["broke"], {"trades": 1, "won": 0, "pnl": -300.0})
        self.assertIn("6 of 6 trades won", book["bots"]["spy-drive"]["summary"])
        self.assertIn("6 of my 6 wins went with the market", book["bots"]["spy-drive"]["summary"])
        self.assertTrue(book["bots"]["iwm-drive"]["notes"][-1].endswith("broke my habit (went against the market): −$300."))

    def test_catch_up_writes_the_playbook_and_the_bots_notes_beside_their_notebook(self):
        root = Path(self.tmp.name) / "optionsbots" / "data"
        (root / "native").mkdir(parents=True)
        (root / "learn").mkdir()
        db = _db(root / "native" / "paper.db")
        tj.catch_up(db, self.brain, {}, now=datetime(2026, 12, 3, 21, 20, tzinfo=timezone.utc))
        self.assertTrue((self.brain / tj.FOLDER / f"{tj.PLAYBOOK}.md").exists())
        book = json.loads((root / "learn" / "playbook.json").read_text())
        self.assertEqual(book["updated"], "2026-12-03")
        self.assertIn("what worked", book["bots"]["spy-drive"]["notes"][0])


class WhatIfTests(unittest.TestCase):
    def test_it_compares_the_trades_as_taken_with_only_the_ones_that_matched(self):
        c = {"followed": [{"pnl": 100.0}, {"pnl": -40.0}, {"pnl": 60.0}], "broke": [{"pnl": -300.0}]}
        line = tj.what_if(c)
        self.assertIn("As traded: 2 of 4 won (50%), −$180.", line)
        self.assertIn("Taking only the trades that matched the habits: 2 of 3 won (67%), +$120.", line)
        self.assertIn("1 trade skipped so far", line)

    def test_nothing_to_compare_while_every_trade_matches(self):
        line = tj.what_if({"followed": [{"pnl": 100.0}], "broke": []})
        self.assertIn("would have changed nothing yet", line)


if __name__ == "__main__":
    unittest.main()
