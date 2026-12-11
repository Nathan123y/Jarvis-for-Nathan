"""The morning batch's tip after one failed try (12-10 10:53: a download blip, "ffmpeg exited with code 8", used up the
19:30 tip for the whole day while four good moments waited) and Gemini's exact reach into a long video (12-11: a
window ending at exactly 60,000 s was refused with 400 INVALID_ARGUMENT)."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from worker import guides as g
from worker import tips


class ReachTests(unittest.TestCase):
    def test_no_window_ends_at_or_past_60000_s(self):
        w = tips.windows(122690, 20)                        # MKIceAndFire's 34-hour walkthrough
        self.assertTrue(all(b < 60000 for a, b in w))
        self.assertEqual(w[-1][1], 59999)

    def test_a_close_watch_near_the_limit_stays_inside_it(self):
        seen = []

        def watch(url, a, b, prompt, detail=False, log=None):
            seen.append((a, b))
            return None
        with patch.object(tips, "watch", side_effect=watch), patch.object(g, "settings", return_value={"game": "GTA 6"}):
            with self.assertRaises(g.Busy):
                tips.detail({"url": "u", "start": 59950, "end": 59996, "lesson": "x"}, log=lambda m: None)
        self.assertEqual(seen, [(59944, 59999)])


class FetchTests(unittest.TestCase):
    def test_a_failed_download_is_tried_again(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "footage.mp4"
            calls = []

            def ydl(**kw):
                y = MagicMock()

                def download(urls):
                    calls.append(1)
                    if len(calls) == 1:
                        dest.write_bytes(b"half")               # a half-written file must not count as done
                        raise RuntimeError("ERROR: ffmpeg exited with code 8")
                    dest.write_bytes(b"whole")
                y.__enter__.return_value.download.side_effect = download
                return y
            with patch.object(tips.cs, "_ydl", side_effect=ydl), patch.object(tips.time, "sleep"):
                out = tips.fetch({"url": "u"}, {"a": 0, "b": 10}, dest, log=lambda m: None)
            self.assertEqual(len(calls), 2)
            self.assertEqual(out.read_bytes(), b"whole")

    def test_it_gives_up_after_its_tries(self):
        with tempfile.TemporaryDirectory() as d:
            y = MagicMock()
            y.__enter__.return_value.download.side_effect = RuntimeError("ERROR: ffmpeg exited with code 8")
            with patch.object(tips.cs, "_ydl", return_value=y), patch.object(tips.time, "sleep"):
                with self.assertRaises(RuntimeError):
                    tips.fetch({"url": "u"}, {"a": 0, "b": 10}, Path(d) / "f.mp4", log=lambda m: None)
            self.assertEqual(y.__enter__.return_value.download.call_count, tips.FETCH_TRIES)


class BatchRetryTests(unittest.TestCase):
    def _rig(self, d, make):
        cfg = dict(g.DEFAULTS, start_date="2026-11-13", time="", short_times="", tip_times="15:00,19:30",
                   schedule_ahead=True, batch_time="05:00")
        delivered = []
        patches = [patch.object(g, "STATE", Path(d) / "guides.json"), patch.object(g, "settings", lambda: cfg),
                   patch.object(g, "queue_followups"), patch.object(tips, "make", side_effect=make),
                   patch.object(tips, "top_up"),
                   patch.object(g.GuideService, "deliver", side_effect=lambda rec, cfg, at=None: delivered.append(rec) or "posted")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return g.GuideService(log=lambda m: None), delivered

    def _clear_wait(self):
        st = g.wv.load_state(g.STATE)
        st["busy_until"] = 0
        g.wv.save_state(st, g.STATE)

    def test_one_failed_try_keeps_the_time_and_finishes_the_same_tip(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "20261210-105014-tip"
            job.mkdir()
            resumes = []

            def make(cfg, log, resume=None):
                resumes.append(resume)
                if len(resumes) == 1:
                    exc = RuntimeError("ERROR: ffmpeg exited with code 8")
                    exc.job = job
                    raise exc
                return {"kind": "tip", "path": "t.mp4", "title": "t", "seconds": 40, "made": 1.0}
            svc, delivered = self._rig(d, make)
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 0)), "waiting")
            st = g.wv.load_state(g.STATE)
            self.assertEqual((st.get("tip_slots") or {}).get("2026-12-11", []), [])        # 15:00 still open
            self.assertEqual(st["tip_retry"], {"fails": 1, "job": str(job)})
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 5)), "")                # waits its 30 minutes
            self._clear_wait()
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 31)), "posted")
            self.assertEqual(resumes, [None, job])                                           # the same tip, finished
            st = g.wv.load_state(g.STATE)
            self.assertNotIn("tip_retry", st)
            self.assertEqual(st["tip_slots"]["2026-12-11"], ["15:00"])
            self.assertEqual(len(delivered), 1)

    def test_a_second_failure_takes_a_new_moment_and_a_third_lets_the_time_go(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "job"
            job.mkdir()
            resumes = []

            def make(cfg, log, resume=None):
                resumes.append(resume)
                exc = RuntimeError("ffmpeg couldn't cut piece 3")
                exc.job = job
                raise exc
            svc, _ = self._rig(d, make)
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 0)), "waiting")
            self._clear_wait()
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 31)), "waiting")
            self._clear_wait()
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 6, 2)), "failed")
            self.assertEqual(resumes, [None, job, None])
            st = g.wv.load_state(g.STATE)
            self.assertEqual(st["tip_slots"]["2026-12-11"], ["15:00"])                      # given up after 3 tries
            self.assertNotIn("tip_retry", st)

    def test_busy_gemini_after_the_moment_was_taken_keeps_that_tip(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "job"
            job.mkdir()

            def make(cfg, log, resume=None):
                exc = g.Busy("no voice yet")
                exc.job = job
                raise exc
            svc, _ = self._rig(d, make)
            self.assertEqual(svc.run_once(datetime(2026, 12, 11, 5, 0)), "waiting")
            self.assertEqual(g.wv.load_state(g.STATE)["tip_retry"], {"fails": 0, "job": str(job)})


class MakeTagsItsJobTests(unittest.TestCase):
    def test_a_failure_after_the_moment_was_taken_carries_the_job(self):
        moments = [{"source": "s", "start": 10, "end": 40, "lesson": "l", "title": "T", "url": "u", "score": 9}]
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "detail", return_value={"a": 4.0, "b": 46.0, "shots": [], "facts": [], "doubts": []}), \
                    patch.object(tips, "write_script", side_effect=RuntimeError("claude is out")):
                st = tips.load()
                st["moments"] = moments
                tips.save(st)
                with self.assertRaises(RuntimeError) as ctx:
                    tips.make({}, lambda m: None)
                self.assertTrue((ctx.exception.job / "moment.json").exists())

    def test_no_moment_no_job(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "scout", return_value=0):
                with self.assertRaises(g.Busy) as ctx:
                    tips.make({}, lambda m: None)
                self.assertFalse(hasattr(ctx.exception, "job"))


if __name__ == "__main__":
    unittest.main()
