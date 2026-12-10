"""ChatGPT jersey art: prompts carry no real teams, the art lands whole in the inbox, failures are counted."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from worker import jersey_studio as js

REAL = ["barcelona", "lakers", "madrid", "raiders", "dolphins", "kobe", "ronaldinho", "edwards", "lamar", "bulls",
        "celtics", "warriors", "heat", "messi", "jordan", "timberwolves", "ravens", "mamba", "rose city"]


class StudioTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.tmp = Path(self._d.name)

    def tearDown(self):
        self._d.cleanup()

    def test_no_real_team_or_player_in_any_prompt(self):
        for c in js.CONCEPTS:
            text = (js.prompt(c) + " " + c[6]).lower()
            for word in REAL:
                self.assertNotIn(word, text.replace("no real team", ""), f"{c[0]} mentions {word}")

    def test_soccer_asks_for_sleeves(self):
        self.assertIn("sleeve.png", js.prompt(js.concept("sunset-tide")))
        self.assertIn("sleeve.png", js.prompt(js.concept("starfire")))       # every new jersey is soccer now
        self.assertNotIn("basketball", js.prompt(js.concept("gingerbread")).split("THE STYLE")[0])

    def fake_codex(self, names, size=(1024, 1536)):
        def run(argv, **kw):
            for n in names:
                Image.new("RGB", size, (10, 20, 60)).save(Path(kw["cwd"]) / n)
            return mock.Mock(returncode=0, stdout="", stderr="")
        return run

    def test_generate_puts_the_art_in_the_inbox(self):
        with mock.patch.object(js, "codex_bin", return_value="codex"):
            out = js.generate("sunset-tide", inbox=self.tmp / "inbox",
                              run=self.fake_codex(["front.png", "back.png", "sleeve.png"]))
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["back.png", "front.png", "info.txt", "sleeve.png"])
        self.assertIn("soccer", (out / "info.txt").read_text())

    def test_missing_art_fails_and_leaves_nothing(self):
        with mock.patch.object(js, "codex_bin", return_value="codex"):
            with self.assertRaises(RuntimeError):
                js.generate("starfire", inbox=self.tmp / "inbox", run=self.fake_codex(["front.png", "back.png"]))
        self.assertFalse((self.tmp / "inbox" / "starfire").exists())

    def test_next_concepts_skips_made_and_twice_failed(self):
        path = self.tmp / "s.json"
        js.save({"made": {"starfire": 1}, "failed": {"garnet-royale": 2}}, path)
        self.assertEqual(js.next_concepts(1, path), [js.CONCEPTS[0][0]])
        js.save({"made": {"starfire": 1, "north-pole": 1}, "failed": {"candy-cane": 2}}, path)
        self.assertEqual(js.next_concepts(1, path), ["frostbite"])

    def test_when_every_concept_is_drawn_new_ones_are_invented_and_drawn_next(self):
        path = self.tmp / "s.json"
        js.save({"made": {c[0]: 1 for c in js.CONCEPTS}, "failed": {}}, path)
        self.assertEqual(js.next_concepts(1, path), [])                 # without invent_more nothing new
        answer = [{"name": "Tidepool", "number": "5", "palette": "sea green base, sand support, coral accent",
                   "graphics": "rock-pool ripples and starfish outlines flowing into curved stripes",
                   "title": "Tidepool Vintage Soccer Jersey Y2K Streetwear Green Sand Coral"},
                  {"name": "GALAXY", "number": "9", "palette": "black, purple", "graphics": "stars",
                   "title": "Galaxy Vintage Soccer Jersey"},                     # a real team's name: dropped
                  {"name": "MICKEY WAVE", "number": "3", "palette": "red", "graphics": "waves",
                   "title": "Mickey Wave Vintage Soccer Jersey"},                # a protected character: dropped
                  {"name": "EMBER", "number": "31", "palette": "red", "graphics": "flames",
                   "title": "Ember Vintage Soccer Jersey"},                      # already made: dropped
                  {"name": "", "number": "4"}]                                   # incomplete: dropped
        real = js.invent
        with mock.patch.object(js, "invent", side_effect=lambda n, p, log: real(n, p, log, ask=lambda prompt: answer)):
            self.assertEqual(js.next_concepts(1, path, invent_more=True, log=lambda m: None), ["tidepool"])
        c = js.concept("tidepool", path)
        self.assertEqual(c[1:4], ("TIDEPOOL", "soccer", "5"))
        self.assertIn("sleeve.png", js.prompt(c))
        with mock.patch.object(js, "codex_bin", return_value="codex"):
            out = js.generate("tidepool", inbox=self.tmp / "inbox", state=path,
                              run=self.fake_codex(["front.png", "back.png", "sleeve.png"]))
        self.assertIn("title: Tidepool Vintage Soccer Jersey", (out / "info.txt").read_text())

    def test_an_empty_or_broken_answer_invents_nothing(self):
        path = self.tmp / "s.json"
        js.save({"made": {c[0]: 1 for c in js.CONCEPTS}, "failed": {}}, path)
        for answer in (None, {"oops": 1}, [], "text"):
            self.assertEqual(js.invent(6, path, log=lambda m: None, ask=lambda prompt: answer), [])
        self.assertEqual(js.load(path).get("invented", []), [])

    def test_the_invent_prompt_lists_what_was_made_and_the_season(self):
        seen = []
        js.invent(3, self.tmp / "s.json", log=lambda m: None, ask=lambda prompt: seen.append(prompt) or [])
        self.assertIn("GLACIER", seen[0])
        self.assertIn("no real team", seen[0].lower())


if __name__ == "__main__":
    unittest.main()
