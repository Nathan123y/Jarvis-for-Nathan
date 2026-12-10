"""Tip Shorts keep finding moments when one source video can't be watched: Gemini refuses age-restricted, private
and removed YouTube videos (403), and Ve2M5i_DSKI stopped every scout from 12-09 because the refusal was taken for
"Gemini is busy"."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from worker import guides as g
from worker import tips

REFUSED = RuntimeError("403 PERMISSION_DENIED. {'error': {'code': 403, 'message': 'The caller does not have permission'}}")
BUSY = RuntimeError("503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is currently experiencing high demand'}}")


def _client(video_error=None, text_ok=True):
    c = MagicMock()

    def gen(model, contents, config=None):
        if isinstance(contents, str):                       # the one-word text question
            if not text_ok:
                raise REFUSED
            return MagicMock(text="ok")
        if video_error:
            raise video_error
        return MagicMock(text='{"is_game": true, "commentary": false, "moments": []}')
    c.models.generate_content.side_effect = gen
    return c


class WatchTests(unittest.TestCase):
    def _watch(self, c):
        from core import gemini
        with patch.object(gemini, "client", return_value=c), patch.object(tips.time, "sleep"):
            return tips.watch("https://www.youtube.com/watch?v=Ve2M5i_DSKI", 0, 600, "prompt", log=lambda m: None)

    def test_a_refused_video_is_unwatchable_once_gemini_answers_text(self):
        c = _client(video_error=REFUSED)
        with self.assertRaises(tips.Unwatchable):
            self._watch(c)
        video_calls = [x for x in c.models.generate_content.call_args_list if not isinstance(x.kwargs["contents"], str)]
        self.assertEqual(len(video_calls), 1)               # no point asking the other models

    def test_a_refused_key_is_not_blamed_on_the_video(self):
        self.assertIsNone(self._watch(_client(video_error=REFUSED, text_ok=False)))

    def test_a_busy_gemini_is_still_just_a_try_again_later(self):
        self.assertIsNone(self._watch(_client(video_error=BUSY)))


class ScoutTests(unittest.TestCase):
    def test_an_unwatchable_source_is_skipped_for_good_and_the_next_one_is_watched(self):
        sources = [{"id": "Ve2M5i_DSKI", "title": "Walkthrough age-restricted", "duration": 3600, "views": 9},
                   {"id": "BGUTv2K_SWs", "title": "Walkthrough fine", "duration": 3600, "views": 8}]
        moment = {"start": 30, "end": 80, "lesson": "rob the cash store from the back door", "title": "How to rob",
                  "score": 8, "steps": "s", "payoff": "p"}

        def watch(url, a, b, prompt, detail=False, log=print):
            if "Ve2M5i_DSKI" in url:
                raise tips.Unwatchable("Gemini can't open Ve2M5i_DSKI")
            return {"is_game": True, "commentary": False, "moments": [moment]}

        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(tips, "watch", side_effect=watch), \
                    patch.object(tips, "find_sources", return_value=sources):
                st = tips.load()
                st["sources"], st["sources_day"] = sources, tips.datetime.now().date().isoformat()
                tips.save(st)
                self.assertEqual(tips.scout(lambda m: None, want=1), 1)
                st = tips.load()
                self.assertEqual(st["bad"], ["Ve2M5i_DSKI"])
                self.assertEqual([m["source"] for m in st["moments"]], ["BGUTv2K_SWs"])


class MakeTests(unittest.TestCase):
    def test_a_waiting_moment_whose_video_went_unwatchable_takes_its_siblings_with_it(self):
        moments = [{"source": "gone", "start": 10, "end": 40, "lesson": "first", "title": "First", "url": "u1", "score": 9},
                   {"source": "gone", "start": 400, "end": 440, "lesson": "second", "title": "Second", "url": "u1", "score": 8},
                   {"source": "fine", "start": 50, "end": 90, "lesson": "third", "title": "Third", "url": "u2", "score": 7}]
        seen = []

        def detail(m, log):
            seen.append(m["lesson"])
            if m["source"] == "gone":
                raise tips.Unwatchable("Gemini can't open it")
            return {"a": 44.0, "b": 96.0, "shots": [], "facts": [], "doubts": []}

        class Stop(Exception):
            pass
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "detail", side_effect=detail), patch.object(tips, "write_script", side_effect=Stop):
                st = tips.load()
                st["moments"] = moments
                tips.save(st)
                with self.assertRaises(Stop):
                    tips.make({}, lambda m: None)
                st = tips.load()
        self.assertEqual(seen, ["first", "third"])          # the second moment of the same video isn't even tried
        self.assertEqual(st["bad"], ["gone"])
        self.assertEqual(st["moments"], [])

    def test_moments_of_a_source_only_kept_from_scouting_are_still_used(self):
        """st["bad"] also holds sources whose later stretch had a facecam: their waiting moments are fine (12-10 03:30 the
        morning batch skipped both waiting moments because of that)."""
        moments = [{"source": "scouted-out", "start": 10, "end": 40, "lesson": "first", "title": "First", "url": "u1", "score": 9}]

        class Stop(Exception):
            pass
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "detail", return_value={"a": 4.0, "b": 46.0, "shots": [], "facts": [], "doubts": []}), \
                    patch.object(tips, "write_script", side_effect=Stop):
                st = tips.load()
                st["moments"], st["bad"] = moments, ["scouted-out"]
                tips.save(st)
                with self.assertRaises(Stop):                    # it went on to write the script: the moment was used
                    tips.make({}, lambda m: None)


if __name__ == "__main__":
    unittest.main()
