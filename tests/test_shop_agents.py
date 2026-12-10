import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import worker.shop as ws
from worker import shop_agents as sa
from tests.test_etsy_shop import FakeClients, _Base


class ThinkingClients(FakeClients):
    """FakeClients that can also 'think' (the agents' Gemini calls), with canned answers."""

    def __init__(self, *a, answers=None, **k):
        super().__init__(*a, **k)
        self.answers, self.asked = list(answers or []), []

    def ask(self, prompt):
        self.asked.append(prompt)
        return self.answers.pop(0) if self.answers else None


class NotebookTests(unittest.TestCase):
    def test_scout_picks_once_a_day_and_falls_back_to_the_raw_feeds(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        asks = []
        ask = lambda p: asks.append(p) or {"picks": [{"phrase": "Black Cat Clapping", "where": "KYM", "why": "x", "angle": "y"}]}
        text = sa.scout(nb, "KYM:\n- Black Cat Clapping", ask, "2026-10-25")
        self.assertIn('"Black Cat Clapping"', text)
        sa.scout(nb, "KYM:\n- Black Cat Clapping", ask, "2026-10-25")
        self.assertEqual(len(asks), 1)
        self.assertEqual(nb["feed"][-1]["from"], "scout")
        nb2 = sa.load(Path("/nonexistent/nb.json"))
        self.assertEqual(sa.scout(nb2, "raw feeds", lambda p: None, "2026-10-25"), "raw feeds")

    def test_winners_take_turns_with_fresh_trends(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        self.assertIsNone(sa.next_spinoff(nb, False, 0))                       # no winner yet: trends only
        nb["winners"] = [{"design": "a", "sales": 3, "at": 1}, {"design": "b", "sales": 1, "at": 2}]
        self.assertEqual(sa.next_spinoff(nb, False, 0), "a")
        self.assertIsNone(sa.next_spinoff(nb, True, 1))                        # the day after a spin-off: trends
        self.assertEqual(sa.next_spinoff(nb, False, 1), "b")

    def test_a_focus_design_takes_the_spinoffs_until_its_date(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        nb["winners"] = [{"design": "a", "sales": 3, "at": 1}]
        nb["focus"] = [{"design": "g", "why": "TikTok clicks", "until": "2026-12-10"}]
        self.assertEqual(sa.next_spinoff(nb, False, 0, "2026-11-28"), "g")
        self.assertEqual(sa.next_spinoff(nb, False, 1, "2026-11-28"), "g")
        self.assertIsNone(sa.next_spinoff(nb, True, 1, "2026-11-28"))           # still every other day without winner_focus
        self.assertEqual(sa.next_spinoff(nb, False, 0, "2026-12-11"), "a")      # expired: back to the best seller

    def test_the_analyst_rewrites_the_notebook_from_results(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        nb["lessons"] = ["old lesson"]
        sa.problem(nb, "Designer's idea was refused: protected name (jordans)", clock=lambda: 5)
        st = {"designs": [{"id": "a", "slogan": "MY DAILY DRIVER IS ANXIETY", "niche": "adulting", "made": 0,
                           "products": {"tee": {"published": True}}}]}
        nb["winners"] = [{"design": "a", "slogan": "MY DAILY DRIVER IS ANXIETY", "sales": 2, "revenue": 45.98}]
        seen = []
        ok = sa.review(nb, st, lambda p: seen.append(p) or {"lessons": ["Anxiety jokes sell", "Avoid brand names"],
                                                           "double_down": ["adulting anxiety"], "avoid": []}, clock=lambda: 10)
        self.assertTrue(ok)
        self.assertIn("SOLD 2 ($45.98)", seen[0])
        self.assertIn("protected name (jordans)", seen[0])
        self.assertEqual(nb["lessons"], ["Anxiety jokes sell", "Avoid brand names"])
        self.assertIn("Make more of: adulting anxiety", sa.lessons_text(nb))
        self.assertFalse(sa.review(nb, st, lambda p: None))                    # no answer: the old notes stay
        self.assertEqual(nb["lessons"], ["Anxiety jokes sell", "Avoid brand names"])

    def test_the_analyst_sees_every_marketplace_a_design_is_on_and_old_winners(self):
        took = {"published": True, "url": "https://www.ebay.com/itm/1"}
        d = {"id": "new", "slogan": "SMALL TALK? IN THIS ECONOMY?", "niche": "introverts", "made": 0, "products": {},
             "channels": {"ebay": {"tee": took, "hoodie": {"published": True, "url": ""}},      # eBay never took the hoodie
                          "tiktok": {"tank": {"published": True, "url": ""}},
                          "popup": {"tee": {"published": True, "url": "u"}, "mug": {"published": True, "url": "u"}}}}
        self.assertEqual(sa.live_on(d), "eBay: tee; our own store: 2 products")
        self.assertEqual(sa.live_on({"products": {"mug": {"published": True}}}), "Etsy: mug")
        self.assertEqual(sa.live_on({"channels": {"tiktok": {"tee": {"published": True, "url": ""}}}}), "nothing yet")
        winner = {"id": "w", "slogan": "I'M LOSING MY TINSEL", "niche": "holiday stress", "made": 0,
                  "channels": {"ebay": {"tee": took}}}
        st = {"designs": [winner] + [dict(d, id=f"n{i}") for i in range(60)]}                # the winner is 61 designs back
        nb = sa.load(Path("/nonexistent/nb.json"))
        nb["winners"] = [{"design": "w", "slogan": "I'M LOSING MY TINSEL", "sales": 1, "revenue": 22.99}]
        seen = []
        sa.review(nb, st, lambda p: seen.append(p) or {"lessons": ["x"]}, clock=lambda: 10)
        self.assertIn("live on eBay: tee; our own store: 2 products", seen[0])
        self.assertIn("I'M LOSING MY TINSEL", seen[0])
        self.assertIn("SOLD 1 ($22.99)", seen[0])
        self.assertEqual(seen[0].count("· no sales"), 60)

    def test_ad_spy_market_notes_reach_the_designer_until_their_date_and_survive_the_analyst(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        self.assertEqual(nb["market"], [])
        nb["market"] = [{"text": "Top sellers lead the title with the gift recipient", "until": "2999-01-01"},
                        {"text": "old teardown", "until": "2000-01-01"}]
        text = sa.lessons_text(nb)
        self.assertIn("Top sellers lead the title with the gift recipient", text)
        self.assertNotIn("old teardown", text)
        self.assertIn("never their art", text)
        sa.review(nb, {"designs": []}, lambda p: {"lessons": ["new"], "double_down": [], "avoid": []}, clock=lambda: 10)
        self.assertEqual(len(nb["market"]), 2)                                  # the nightly rewrite leaves them alone


class CycleTests(_Base):
    def test_a_sale_turns_into_spin_offs_that_the_designer_makes_from_the_winner(self):
        c = ThinkingClients(shops=[{"id": 9, "sales_channel": "etsy"}])
        s = self.shop(c)
        svc = ws.ShopService(log=lambda m: None, notify=lambda k, t: self.sent.append((k, t)))
        rec = s.make_design()
        st = ws.load_state(self.dir / "s.json")
        st["make_spinoff"] = [rec["id"]]
        ws.save_state(st, self.dir / "s.json")
        with patch.object(ws, "settings", lambda: dict(ws.DEFAULTS, designs_per_day=0)), \
                patch("worker.storefront.publish", lambda *a, **k: ""):
            svc.run_once(s, now=datetime.fromtimestamp(1_792_900_000).replace(hour=12))
        st = ws.load_state(self.dir / "s.json")
        self.assertEqual(st["designs"][-1]["spinoff_of"], rec["id"])
        self.assertEqual(st["make_spinoff"], [])
        self.assertIn("SPIN-OFF OF A WINNER", c.notes)
        self.assertEqual(c.trending, "")                                       # a spin-off ignores the trend list
        feed = sa.load(self.dir / "notebook.json")["feed"]
        self.assertIn("a spin-off of", feed[-1]["text"])

    def test_a_winners_spin_off_keeps_its_look_products_and_season(self):
        c = ThinkingClients(shops=[{"id": 9, "sales_channel": "etsy"}])
        s = self.shop(c)
        rec = s.make_design(season="christmas", style="sweater")
        spin = s.make_design(spinoff=rec["id"])
        self.assertEqual(spin["style"], "sweater")
        self.assertEqual(spin["season"], "christmas")
        self.assertEqual(spin["only"], ws.SWEATER_PRODUCTS)
        self.assertTrue(spin["title"].startswith("Ugly Christmas Sweater"))
        self.assertIn(rec["title"], c.notes)

    def test_winner_focus_makes_every_daily_design_a_spin_off_without_using_a_holiday_slot(self):
        c = ThinkingClients(shops=[{"id": 9, "sales_channel": "etsy"}])
        s = self.shop(c)
        svc = ws.ShopService(log=lambda m: None, notify=lambda k, t: self.sent.append((k, t)))
        rec = s.make_design(season="christmas", style="sweater")
        nb = sa.load(self.dir / "notebook.json")
        nb["winners"] = [{"design": rec["id"], "slogan": "X", "sales": 1, "at": 1}]
        sa.save(nb, self.dir / "notebook.json")
        st = ws.load_state(self.dir / "s.json")
        st["last_was_spinoff"] = True                                          # focus ignores the old take-turns rule
        for d in st["designs"]:
            d["made"] = 1_000_000_000                                          # the winner isn't one of today's designs
        ws.save_state(st, self.dir / "s.json")
        now = datetime(2026, 11, 20, 0, 5)                                     # Christmas only, no Thanksgiving turn
        cfg = dict(ws.DEFAULTS, time="00:00", designs_per_day=1, holiday_per_day=0)
        with patch.object(ws, "settings", lambda: cfg), patch.object(ws, "video_topics", lambda *a: []), \
                patch("worker.storefront.publish", lambda *a, **k: ""):
            s.clock = lambda: now.timestamp()
            svc.run_once(s, now=now)
        st = ws.load_state(self.dir / "s.json")
        self.assertEqual(st["designs"][-1].get("spinoff_of"), rec["id"])
        self.assertTrue(st["designs"][-1]["only"])
        count = len(st["designs"])
        with patch.object(ws, "settings", lambda: cfg), patch.object(ws, "video_topics", lambda *a: []), \
                patch("worker.storefront.publish", lambda *a, **k: ""):
            svc.run_once(s, now=now)                                           # today's daily design is done: no second one
        self.assertEqual(len(ws.load_state(self.dir / "s.json")["designs"]), count)

    def test_daily_designs_without_a_winner_go_to_the_buyers_who_buy_on_ebay(self):
        c = ThinkingClients(shops=[{"id": 9, "sales_channel": "etsy"}])
        s = self.shop(c)
        svc = ws.ShopService(log=lambda m: None, notify=lambda k, t: self.sent.append((k, t)))
        now = datetime(2027, 3, 3, 0, 5)                                       # no season running
        s.clock = lambda: now.timestamp()
        notes = []
        for line, want in (("seller", "seller"), ("", None)):
            cfg = dict(ws.DEFAULTS, time="00:00", designs_per_day=1, holiday_per_day=0, daily_line=line)
            st = ws.load_state(self.dir / "s.json")
            for d in st["designs"]:
                d["made"] = 1_000_000_000                                      # yesterday's: today's slot is free
            ws.save_state(st, self.dir / "s.json")
            with patch.object(ws, "settings", lambda: cfg), patch.object(ws, "video_topics", lambda *a: []), \
                    patch("worker.storefront.publish", lambda *a, **k: ""):
                svc.run_once(s, now=now)
            notes.append(c.notes)
            rec = ws.load_state(self.dir / "s.json")["designs"][-1]
            self.assertEqual(rec.get("style"), want)
            self.assertNotIn("season", rec)
            self.assertNotIn("only", rec)                                      # the usual products, eBay's tee among them
        seller = ws.load_state(self.dir / "s.json")["designs"][-2]
        self.assertIn(seller["audience"], ws.LINES["seller"]["audiences"])
        self.assertEqual(seller["look"], "retro")
        self.assertIn("PICTURE-FIRST", notes[0])
        self.assertIn(seller["audience"], notes[0])
        self.assertNotIn("PICTURE-FIRST", notes[1])
        self.assertIn("cat lovers", ws.SELLER_BUYERS)
        self.assertEqual(len(ws.SELLER_BUYERS), len(set(ws.SELLER_BUYERS)))

    def test_the_scout_picks_viral_things_for_the_buyers_who_buy(self):
        nb = sa.load(Path("/nonexistent/nb.json"))
        asks = []
        ask = lambda p: asks.append(p) or {"picks": [{"phrase": "Snow Leopard Paws", "where": "KYM", "buyer": "cat lovers",
                                                      "why": "x", "angle": "PAW INSPECTION"}]}
        text = sa.scout(nb, "KYM:\n- Snow Leopard Paws", ask, "2026-12-10", buyers="cat lovers, Bigfoot fans")
        self.assertIn("cat lovers, Bigfoot fans", asks[0])
        self.assertIn('"Snow Leopard Paws" (KYM, for cat lovers)', text)

    def test_christmas_winners_stop_spinning_off_after_christmas_orders_close(self):
        self.assertTrue(ws.season_running("christmas", datetime(2026, 12, 14)))
        self.assertFalse(ws.season_running("christmas", datetime(2026, 12, 15)))
        self.assertFalse(ws.season_running(None, datetime(2026, 12, 1)))

    def test_the_evening_review_runs_once_after_nine(self):
        c = ThinkingClients(answers=[{"lessons": ["Short slogans read better"], "double_down": [], "avoid": []}])
        s = self.shop(c)
        svc = ws.ShopService(log=lambda m: None)
        day = datetime(2026, 10, 25)
        self.assertFalse(svc.evening_review(s, day.replace(hour=20)))
        self.assertTrue(svc.evening_review(s, day.replace(hour=21, minute=5)))
        self.assertFalse(svc.evening_review(s, day.replace(hour=22)))
        self.assertEqual(sa.load(self.dir / "notebook.json")["lessons"], ["Short slogans read better"])


if __name__ == "__main__":
    unittest.main()


class VariantNotesTests(unittest.TestCase):
    def test_a_close_variant_keeps_the_winning_words_and_skips_ones_made(self):
        nb = sa.load(Path(tempfile.mkdtemp()) / "nb.json")
        win = {"slogan": "I'M LOSING MY TINSEL", "niche": "holiday stress", "title": "Ugly Christmas Sweater Tee"}
        notes = sa.designer_notes(nb, win, variant=True, taken=["WE'RE ALL LOSING OUR TINSEL"])
        self.assertIn("CLOSE VARIANT", notes)
        self.assertIn("I'M LOSING MY TINSEL", notes)
        self.assertIn("WE'RE ALL LOSING OUR TINSEL", notes)              # already made: pick another
        self.assertIn("NEW joke", sa.designer_notes(nb, win))            # a plain spin-off is still a new joke
