"""Tip Shorts when Gemini flash's free daily quota is spent (12-10: 20 requests a day, gone before 05:00; every
30-minute retry until midnight failed and waited a minute per try)."""
import json
import unittest
from unittest.mock import MagicMock, patch

from worker import guides, tips

URL = "https://www.youtube.com/watch?v=BGUTv2K_SWs"
DAILY = RuntimeError("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota', "
                     "'details': [{'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]}, "
                     "{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '58308s'}]}}")
PER_MINUTE = RuntimeError("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'details': [{'violations': "
                          "[{'quotaId': 'GenerateRequestsPerMinutePerProjectPerModel-FreeTier'}]}]}}")
clock = lambda s: round(s // 60 + (s % 60) / 100, 2)        # 690 s of the video -> 11.30, as flash-lite wrote it
LITE_SHOTS = {"shots": [{"start": clock(684 + 6 * i), "end": clock(690 + 6 * i), "what": f"shot {i}"} for i in range(6)],
              "facts": [], "doubts": []}


def _client(flash_error, lite_answer=None):
    c = MagicMock()

    def gen(model, contents, config=None):
        if model == "gemini-3.5-flash":
            raise flash_error
        return MagicMock(text=json.dumps(lite_answer or {"is_game": True, "moments": []}))
    c.models.generate_content.side_effect = gen
    return c


class DailyQuotaTests(unittest.TestCase):
    def setUp(self):
        tips._OUT_TODAY.clear()
        self.addCleanup(tips._OUT_TODAY.clear)

    def _watch(self, c, detail=True, a=684, b=746):
        from core import gemini
        with patch.object(gemini, "client", return_value=c), patch.object(tips.time, "sleep") as sleep:
            out = tips.watch(URL, a, b, "p", detail=detail, log=lambda m: None)
        return out, [x.kwargs["model"] for x in c.models.generate_content.call_args_list], sleep

    def test_a_spent_daily_quota_lets_flash_lite_watch_closely_without_waiting(self):
        out, models, sleep = self._watch(_client(DAILY, LITE_SHOTS))
        self.assertEqual(models, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(len(out["shots"]), 6)
        sleep.assert_not_called()                          # a minute's wait never brings a daily quota back

    def test_flash_is_not_asked_again_until_its_quota_resets(self):
        self._watch(_client(DAILY, LITE_SHOTS))
        _, models, _ = self._watch(_client(DAILY, LITE_SHOTS))
        self.assertEqual(models, ["gemini-3.5-flash-lite"])
        with patch.object(tips.time, "time", return_value=tips._OUT_TODAY["gemini-3.5-flash"] + 1):
            _, models, _ = self._watch(_client(DAILY, LITE_SHOTS))
        self.assertEqual(models[0], "gemini-3.5-flash")    # the next day flash is tried first again

    def test_a_per_minute_limit_still_just_waits_without_flash_lite(self):
        out, models, sleep = self._watch(_client(PER_MINUTE, LITE_SHOTS))
        self.assertIsNone(out)
        self.assertEqual(models, ["gemini-3.5-flash", "gemini-3.5-flash"])
        self.assertTrue(sleep.called)

    def test_flash_lite_clock_times_are_cut_from_the_right_seconds(self):
        m = {"url": URL, "start": 690.0, "end": 740.0, "lesson": "rob the store"}
        with patch.object(tips, "watch", return_value=LITE_SHOTS), patch.object(guides, "settings", return_value={"game": "GTA 6"}):
            d = tips.detail(m, lambda x: None)
        self.assertEqual([(s["start"], s["end"]) for s in d["shots"]][:3], [(0, 6), (6, 12), (12, 18)])


class ReachTests(unittest.TestCase):
    def test_windows_stop_where_gemini_stops_reading_a_youtube_video(self):   # a 34-hour walkthrough
        w = tips.windows(122690, 20)
        self.assertEqual(w[-1][1], 59999)                    # an end at exactly 60,000 s is refused too (12-11)
        self.assertTrue(all(b < 60000 for a, b in w))
        self.assertEqual(tips.windows(3600, 20), [(0, 1200), (1200, 2400), (2400, 3600)])


class ClockTimeTests(unittest.TestCase):
    def test_stretch_seconds_are_kept(self):
        times = [(0, 2.5), (2.5, 5.5), (5.5, 9), (40, 61)]
        self.assertEqual(tips.from_clock(times, 684, 62), times)

    def test_minutes_dot_seconds_of_the_whole_video_become_stretch_seconds(self):
        self.assertEqual(tips.from_clock([(11.24, 11.38), (12.06, 12.25)], 684, 62), [(0, 14), (42, 61)])

    def test_clock_times_deep_into_a_long_video(self):          # 12-10 09:14: 269.24 ... = 4:29:24 of the walkthrough
        self.assertEqual(tips.from_clock([(269.24, 269.28), (269.28, 269.45), (270.02, 270.20)], 16158, 62),
                         [(6, 10), (10, 27), (44, 62)])

    def test_whole_video_seconds_are_left_to_the_offset_check(self):
        times = [(16160, 16166), (16166, 16175), (16175, 16200)]
        self.assertEqual(tips.from_clock(times, 16158, 62), times)

    def test_early_stretches_are_never_read_as_clocks(self):
        self.assertEqual(tips.from_clock([(0.2, 0.4), (0.4, 0.5)], 0, 62), [(0.2, 0.4), (0.4, 0.5)])

    def test_clock_text_is_read(self):
        self.assertEqual([tips._secs(x) for x in ("11:24", "1:02:03", "7.5", 3, "soon", None)], [684, 3723, 7.5, 3, -1, -1])


if __name__ == "__main__":
    unittest.main()
