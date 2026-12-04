import json
import tempfile
import unittest
from pathlib import Path

from worker import crypto_arena as ca


def state(log):
    agent = {"name": "Fear Buyer", "rule": "buys BTC, ETH and SOL when the Fear & Greed index is 20 or lower", "lives": 11.4,
             "cash": 50.0, "lots": {"BTC/USD": {"spent": 40.0}}, "stake": 100.0, "weeks": 3, "trades": 2, "wins": 1,
             "dead": None, "parent": None}
    dead = dict(agent, name="Dip Bouncer", dead="2026-12-13", lives=0.4)
    return {"season_start": "2026-12-03", "day": "2026-12-13", "agents": [agent, dead],
            "graveyard": [{"name": "Dip Bouncer", "dead": "2026-12-13", "why": "ran out of lives after 9 weeks",
                           "rule": "buys a beaten-down coin"}], "log": log}


class CryptoArenaPageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.json = self.root / "arena.json"
        self.brain = self.root / "Jarvis Brain"

    def test_the_page_shows_standings_graveyard_and_news(self):
        text = ca.page(state([{"day": "2026-12-13", "text": "Dip Bouncer died: it ran out of lives"}]))
        self.assertIn("| **Fear Buyer** | 12 (11.4) | $90.00* | $100.00 | BTC | 3 | 2 (1) |", text)
        self.assertNotIn("**Dip Bouncer** |", text)
        self.assertIn("**Dip Bouncer** died 2026-12-13", text)
        self.assertIn("- 2026-12-13: Dip Bouncer died", text)

    def test_only_new_lives_deaths_and_births_go_to_the_days_log(self):
        lines = []
        log = lambda area, text, **kw: lines.append(text)
        first = [{"day": "2026-12-03", "text": "the arena opened: 7 agents, $137 and 10 lives each"}]
        self.json.write_text(json.dumps(state(first)))
        st = {}
        self.assertTrue(ca.update(self.json, self.brain, st, log=log))
        self.assertEqual(lines, [])                                    # the first read only marks where it is
        self.assertTrue((self.brain / "Trading Journal" / "Crypto Arena.md").exists())
        more = first + [{"day": "2026-12-04", "text": "Fear Buyer bought BTC"},
                        {"day": "2026-12-06", "text": "Fear Buyer gained a life: 11 now ($110.00 of its $100.00)"},
                        {"day": "2026-12-13", "text": "Dip Bouncer died: it ran out of lives"}]
        self.json.write_text(json.dumps(state(more)))
        st["arena_mtime"] = 0
        ca.update(self.json, self.brain, st, log=log)
        self.assertEqual(lines, ["crypto arena: Fear Buyer gained a life: 11 now ($110.00 of its $100.00)",
                                 "crypto arena: Dip Bouncer died: it ran out of lives"])
        self.assertFalse(ca.update(self.json, self.brain, st, log=log))   # unchanged file: nothing


if __name__ == "__main__":
    unittest.main()
