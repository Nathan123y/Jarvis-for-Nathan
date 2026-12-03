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


if __name__ == "__main__":
    unittest.main()
