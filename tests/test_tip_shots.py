"""Tip Shorts: the close shot-by-shot watch of a moment (12-10: an overloaded Gemini cost the tips their moments)."""
import json
import unittest
from unittest.mock import MagicMock, patch

from worker import guides, tips

MOMENT = {"url": "https://www.youtube.com/watch?v=BGUTv2K_SWs", "start": 600, "end": 650, "lesson": "land a seaplane"}
BUSY = RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand")


def shots(start, n=6, step=6):
    return {"shots": [{"start": start + i * step, "end": start + (i + 1) * step, "what": f"shot {i}", "focus": "left"}
                      for i in range(n)], "facts": ["f"], "doubts": []}


class CloseWatchTests(unittest.TestCase):
    def test_no_flash_lite_for_the_close_watch_while_flash_is_overloaded(self):
        c = MagicMock()
        c.models.generate_content.side_effect = BUSY
        from core import gemini
        with patch.object(gemini, "client", return_value=c), patch.object(tips.time, "sleep"):
            self.assertIsNone(tips.watch(MOMENT["url"], 594, 656, "p", detail=True, log=lambda m: None))
            models = [x.kwargs["model"] for x in c.models.generate_content.call_args_list]
            self.assertEqual(models, ["gemini-3.5-flash", "gemini-3.5-flash"])
            c.models.generate_content.reset_mock()
            tips.watch(MOMENT["url"], 0, 600, "p", log=lambda m: None)          # scouting may still use it
            self.assertIn("gemini-3.5-flash-lite", [x.kwargs["model"] for x in c.models.generate_content.call_args_list])

    def test_an_overloaded_gemini_keeps_the_moment_for_later(self):
        with patch.object(tips, "watch", return_value=None), patch.object(guides, "settings", return_value={"game": "GTA 6"}):
            with self.assertRaises(guides.Busy):
                tips.detail(MOMENT, log=lambda m: None)

    def test_shot_times_counted_from_the_stretch(self):
        with patch.object(tips, "watch", return_value=shots(0)), patch.object(guides, "settings", return_value={"game": "GTA 6"}):
            d = tips.detail(MOMENT, log=lambda m: None)
        self.assertEqual((d["a"], d["shots"][0]["start"], len(d["shots"])), (594, 0, 6))

    def test_shot_times_counted_from_the_videos_start_are_moved_into_the_stretch(self):
        with patch.object(tips, "watch", return_value=shots(594)), patch.object(guides, "settings", return_value={"game": "GTA 6"}):
            d = tips.detail(MOMENT, log=lambda m: None)
        self.assertEqual([s["start"] for s in d["shots"]], [0, 6, 12, 18, 24, 30])
        self.assertEqual(d["shots"][0]["focus"], "left")

    def test_a_thin_list_says_what_gemini_sent(self):
        with patch.object(tips, "watch", return_value=shots(2000, n=3)), patch.object(guides, "settings", return_value={"game": "GTA 6"}):
            with self.assertRaises(RuntimeError) as err:
                tips.detail(MOMENT, log=lambda m: None)
        self.assertIn("0 shots of 3 listed: 2000-2006", str(err.exception))


if __name__ == "__main__":
    unittest.main()
