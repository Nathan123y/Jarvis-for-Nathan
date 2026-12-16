"""Scheduled GTA uploads: the morning batch makes the day's videos, uploads them private and YouTube publishes each
at its time (user, 12-10: schedule instead of posting one by one and lagging the Mac)."""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from worker import clips
from worker import guides as g
from worker import social_gate as gate
from worker import tips, yt_schedule as ys, yt_stats

LINK = "https://youtube.com/shorts/abcdefghijk"


def ts(h, m=0, day=10):
    return datetime(2026, 12, day, h, m).timestamp()


class PlanTests(unittest.TestCase):
    def test_nothing_before_the_batch_time(self):
        self.assertIsNone(ys.plan_slot("06:00,17:00,22:00", [], datetime(2026, 12, 10, 4, 59), "05:00"))
        self.assertIsNone(ys.plan_slot("06:00,17:00,22:00", [], datetime(2026, 12, 10, 12, 0), ""))

    def test_the_best_time_first_then_the_others_in_order(self):
        at5 = datetime(2026, 12, 10, 5, 0)
        self.assertEqual(ys.plan_slot("06:00,17:00,22:00", [], at5, "05:00", first="17:00"), "17:00")
        self.assertEqual(ys.plan_slot("06:00,17:00,22:00", ["17:00"], at5, "05:00", first="17:00"), "06:00")
        self.assertEqual(ys.plan_slot("06:00,17:00,22:00", ["17:00", "06:00"], at5, "05:00", first="17:00"), "22:00")
        self.assertIsNone(ys.plan_slot("06:00,17:00,22:00", ["17:00", "06:00", "22:00"], at5, "05:00"))

    def test_a_time_too_close_or_past_is_left_to_post_the_old_way(self):
        self.assertEqual(ys.plan_slot("06:00,17:00", [], datetime(2026, 12, 10, 5, 30), "05:00"), "17:00")  # 06:00: 30 min
        self.assertIsNone(ys.plan_slot("06:00,17:00", [], datetime(2026, 12, 10, 16, 30), "05:00"))


class WorkLeftTests(unittest.TestCase):
    """The YouTube Chrome is closed once this says there's nothing left (worker/social_gate.py)."""

    def left(self, now, clip_slots=(), tip_slots=(), videos=()):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "clips.json").write_text(json.dumps({"slots": {"2026-12-10": list(clip_slots)}, "videos": []}))
            (d / "guides.json").write_text(json.dumps({"tip_slots": {"2026-12-10": list(tip_slots)}, "videos": []}))
            (d / "held.json").write_text(json.dumps({"videos": list(videos)}))
            on = dict(enabled=True, schedule_ahead=True, batch_time="05:00")
            with patch.object(clips, "STATE", d / "clips.json"), patch.object(g, "STATE", d / "guides.json"), \
                    patch.object(clips, "settings", return_value=dict(clips.DEFAULTS, times="17:00,22:00", **on)), \
                    patch.object(g, "settings", return_value=dict(g.DEFAULTS, tip_times="15:00", **on)):
                return ys.work_left(now, d / "held.json")

    def test_until_every_time_is_filled_and_scheduled(self):
        at6, all_clips = datetime(2026, 12, 10, 6, 0), ["17:00", "22:00"]
        self.assertTrue(self.left(at6, ["17:00"], ["15:00"]))                   # the 10 PM clip isn't made yet
        self.assertTrue(self.left(at6, all_clips, []))                          # the tip isn't
        self.assertTrue(self.left(at6, all_clips, ["15:00"], [{"state": "private", "at": ts(17)}]))
        self.assertFalse(self.left(at6, all_clips, ["15:00"], [{"state": "scheduled", "at": ts(17)}]))
        self.assertFalse(self.left(datetime(2026, 12, 10, 4, 0)))               # before the batch: nothing to do yet


class GateTests(unittest.TestCase):
    def test_a_scheduled_post_counts_at_its_time(self):
        cfg = {"accounts": {"youtube": {"niche": "gta", "per_day": 2, "gap_min": 20}}, "paused": [], "recheck_h": 6}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "gate.json"
            gate.record("youtube", now=ts(17), path=path)              # the 5 PM clip, uploaded at 5 AM
            with self.assertRaises(gate.Blocked):                       # 16:50 is ten minutes before it
                gate.check("youtube", "gta", now=ts(5, 10), cfg=cfg, path=path, at=ts(16, 50))
            gate.check("youtube", "gta", now=ts(5, 10), cfg=cfg, path=path, at=ts(22))
            gate.check("youtube", "gta", now=ts(5, 10), cfg=cfg, path=path)   # posting now is far from 5 PM
            gate.record("youtube", now=ts(22), path=path)
            with self.assertRaises(gate.Blocked):                       # two on the 10th already
                gate.check("youtube", "gta", now=ts(5, 20), cfg=cfg, path=path, at=ts(19))
            gate.check("youtube", "gta", now=ts(5, 20), cfg=cfg, path=path, at=ts(17, day=11))


class ClipBatchTests(unittest.TestCase):
    CFG = dict(clips.DEFAULTS, times="06:00,17:00,22:00", best_time="17:00", schedule_ahead=True, batch_time="05:00")

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.inbox = d / "inbox"
        self.inbox.mkdir()
        self.patches = [patch.object(clips, "STATE", d / "clips.json"), patch.object(clips, "INBOX", self.inbox),
                        patch.object(clips, "SKIPPED", self.inbox / "skipped"), patch.object(clips, "settings", lambda: dict(self.CFG)),
                        patch.object(clips, "inbox", lambda: sorted(self.inbox.glob("*.mp4"))),
                        patch.object(clips, "streamer_scores", return_value={"zack": 0.5, "xqc": -0.2})]
        for p in self.patches:
            p.start()
        self.svc = clips.ClipService(log=lambda m: None)
        self.svc._scout = lambda st: None

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def _rec(self, src):
        return {"path": str(src) + ".out", "title": src.name, "caption": "c", "src": str(src), "key": clips.fingerprint(src), "made": 1.0}

    def _clips(self, *names):
        for n in names:
            (self.inbox / n).write_bytes(n.encode() * 3)

    def test_the_morning_batch_fills_the_best_time_with_the_best_clip_then_the_rest(self):
        self._clips("@xqc a.mp4", "@zack b.mp4", "@other c.mp4", "@other d.mp4")
        with patch.object(clips, "make", side_effect=lambda src, cfg, log: self._rec(src)), \
                patch.object(self.svc, "deliver", return_value="posted") as deliver:
            self.assertEqual(self.svc.run_once(datetime(2026, 12, 10, 4, 30)), "")          # before the batch
            got = []
            for minute in (0, 4, 8, 12):
                self.svc.run_once(datetime(2026, 12, 10, 5, minute))
            for call in deliver.call_args_list:
                got.append((Path(call.args[0]["src"]).name, call.kwargs["publish_at"]))
        self.assertEqual(got, [("@zack b.mp4", datetime(2026, 12, 10, 17, 0)),       # the best streamer, at 5 PM
                               ("@other c.mp4", datetime(2026, 12, 10, 6, 0)),
                               ("@other d.mp4", datetime(2026, 12, 10, 22, 0))])
        st = clips.wv.load_state(clips.STATE)
        self.assertEqual(st["slots"], {"2026-12-10": ["17:00", "06:00", "22:00"]})
        self.assertNotIn("last_post", st)                                              # nothing went public yet

    def test_live_moments_wait_for_the_batch_instead_of_posting_now(self):
        self._clips("@kai live-1-50.mp4")
        st = clips.wv.load_state(clips.STATE)
        st["slots"] = {"2026-12-10": ["06:00", "17:00", "22:00"]}
        clips.wv.save_state(st, clips.STATE)
        with patch.object(clips, "make", side_effect=lambda src, cfg, log: self._rec(src)), \
                patch.object(self.svc, "deliver", return_value="posted") as deliver:
            self.assertEqual(self.svc.run_once(datetime(2026, 12, 10, 12, 40)), "")
            self.assertEqual(deliver.call_count, 0)

    def test_a_clip_that_wont_upload_leaves_its_time_open_and_the_batch_waits_an_hour(self):
        self._clips("@zack b.mp4", "@other c.mp4")
        with patch.object(clips, "make", side_effect=lambda src, cfg, log: self._rec(src)), \
                patch.object(self.svc, "deliver", return_value="failed") as deliver:
            self.svc.run_once(datetime(2026, 12, 10, 5, 0))
            st = clips.wv.load_state(clips.STATE)
            self.assertEqual(st["slots"], {})
            self.assertEqual(self.svc.run_once(datetime(2026, 12, 10, 5, 30)), "")     # waiting
            self.assertEqual(deliver.call_count, 1)
            self.svc.run_once(datetime(2026, 12, 10, 6, 5))                            # 06:00 is due: posted now
            self.assertIsNone(deliver.call_args.kwargs.get("publish_at"))

    def test_a_scheduled_clip_is_held_with_its_time_and_not_texted(self):
        from worker import guides
        src = self.inbox / "@zack b.mp4"
        src.write_bytes(b"bbb")
        rec = self._rec(src)
        Path(rec["path"]).write_bytes(b"video")
        st = clips.wv.load_state(clips.STATE)
        st["videos"] = [rec]
        clips.wv.save_state(st, clips.STATE)
        texts, at = [], datetime(2026, 12, 10, 17, 0)
        with patch.object(clips, "post_settings", return_value={"post": True, "instagram": False}), \
                patch.object(guides, "youtube_upload", return_value=LINK) as up, \
                patch("core.phone_alerts.send_text", side_effect=lambda t, *a, **k: texts.append(t)):
            self.assertEqual(self.svc.deliver(rec, dict(self.CFG, tiktok=False, youtube=True), publish_at=at), "posted")
        self.assertEqual(up.call_args.kwargs["publish_at"], at)
        self.assertEqual(texts, [])
        held = ys.load(clips.STATE.with_name(ys.HELD_NAME))["videos"]
        self.assertEqual([(v["id"], v["at"], v["state"]) for v in held], [("abcdefghijk", at.timestamp(), "private")])
        self.assertEqual(clips.wv.load_state(clips.STATE)["videos"][0]["at"], at.timestamp())
        self.assertFalse(Path(rec["path"]).exists())                                  # up: the file goes


class TipBatchTests(unittest.TestCase):
    def test_the_tips_are_made_in_the_morning_for_their_times(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = dict(g.DEFAULTS, start_date="2026-12-01", time="", short_times="", tip_times="15:00,19:30",
                       schedule_ahead=True, batch_time="05:00")
            n = []

            def make(cfg, log, resume=None):
                n.append(1)
                return {"kind": "tip", "path": f"{d}/{len(n)}.mp4", "title": f"tip {len(n)}", "seconds": 40, "made": 1.0}
            with patch.object(g, "STATE", Path(d) / "guides.json"), patch.object(g, "settings", lambda: cfg), \
                    patch.object(tips, "make", side_effect=make), patch.object(tips, "top_up", return_value=0), \
                    patch.object(g, "queue_followups", return_value=[]), \
                    patch.object(g.GuideService, "deliver", return_value="posted") as deliver:
                svc = g.GuideService(log=lambda m: None)
                self.assertEqual(svc.run_once(datetime(2026, 12, 10, 4, 0)), "")
                self.assertEqual(svc.run_once(datetime(2026, 12, 10, 5, 2)), "posted")
                self.assertEqual(svc.run_once(datetime(2026, 12, 10, 5, 6)), "posted")
                self.assertEqual(svc.run_once(datetime(2026, 12, 10, 5, 10)), "")
                self.assertEqual([c.kwargs["at"] for c in deliver.call_args_list], [ts(15), ts(19, 30)])
                self.assertEqual(g.wv.load_state(g.STATE)["tip_slots"], {"2026-12-10": ["15:00", "19:30"]})

    def test_a_scheduled_tip_is_held_with_its_time_and_not_texted(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tip.mp4"
            f.write_bytes(b"video")
            rec = {"kind": "tip", "path": str(f), "title": "You're Driving WRONG", "seconds": 40, "made": 1.0}
            texts = []
            with patch.object(g, "STATE", Path(d) / "guides.json"), \
                    patch.object(g, "youtube_upload", return_value=LINK) as up, \
                    patch("core.phone_alerts.send_text", side_effect=lambda t, *a, **k: texts.append(t)):
                st = g.wv.load_state(g.STATE)
                st["videos"] = [rec]
                g.wv.save_state(st, g.STATE)
                cfg = dict(g.DEFAULTS, tiktok=False, instagram=False)
                self.assertEqual(g.GuideService(log=lambda m: None).deliver(rec, cfg, at=ts(15)), "posted")
                self.assertEqual(up.call_args.kwargs["publish_at"], datetime(2026, 12, 10, 15, 0))
                v = g.wv.load_state(g.STATE)["videos"][0]
                self.assertEqual((v["posted"], v["link"], v["at"]), (True, LINK, ts(15)))
                self.assertEqual([h["at"] for h in ys.load(Path(d) / ys.HELD_NAME)["videos"]], [ts(15)])
            self.assertEqual(texts, [])

    def test_a_failed_scheduled_upload_is_retried_for_the_same_time(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tip.mp4"
            f.write_bytes(b"video")
            rec = {"kind": "tip", "path": str(f), "title": "t", "seconds": 40, "made": 1.0}
            with patch.object(g, "STATE", Path(d) / "guides.json"), \
                    patch.object(g, "youtube_upload", side_effect=RuntimeError("Timeout")), \
                    patch("core.phone_alerts.send_text"):
                self.assertEqual(g.GuideService(log=lambda m: None).deliver(rec, dict(g.DEFAULTS), at=ts(15)), "waiting")
                self.assertEqual(g.wv.load_state(g.STATE)["pending"]["at"], ts(15))


class HeldTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / ys.HELD_NAME
        self.calls, self.texts = [], []

    def tearDown(self):
        self.dir.cleanup()

    def run_at(self, now, schedule=None, public=None, live=None):
        def sched(vid, at, log):
            self.calls.append(("schedule", vid, at))
            if schedule:
                raise schedule
            return "Scheduled Dec 10, 2026, 5:00 PM"

        def make_public(vid, log):
            self.calls.append(("public", vid))
            if public:
                raise public
        return ys.publish_held(lambda m: None, self.path, now=now, schedule=sched, make_public=make_public,
                               is_public=lambda vid: live, text=self.texts.append, planned=lambda: 5)

    def state(self):
        return [v["state"] for v in ys.load(self.path)["videos"]]

    def no_note(self):
        st = ys.load(self.path)
        st["texted"] = "2026-12-10"                         # the day's note has gone out already
        ys.save(st, self.path)

    def test_an_uploaded_video_is_scheduled_for_its_time(self):
        ys.hold(LINK, "clip", "clip", ts(17), self.path)
        self.assertEqual(self.run_at(ts(5, 10)), "scheduled")
        self.assertEqual(self.calls, [("schedule", "abcdefghijk", datetime(2026, 12, 10, 17, 0))])
        self.assertEqual(self.state(), ["scheduled"])
        self.assertEqual(self.run_at(ts(5, 12)), "")                                   # nothing more until its time

    def test_a_schedule_that_fails_is_tried_again_then_the_video_goes_public_at_its_time(self):
        ys.hold(LINK, "clip", "clip", ts(17), self.path)
        self.no_note()
        self.assertEqual(self.run_at(ts(5, 10), schedule=RuntimeError("no datepicker")), "retry")
        self.assertEqual(self.run_at(ts(5, 15), schedule=RuntimeError("no datepicker")), "")     # waits RETRY_MIN
        self.assertEqual(self.run_at(ts(16, 50)), "")                  # too close to schedule: waits for its time
        self.assertEqual(self.run_at(ts(17, 0)), "public")
        self.assertEqual(self.calls[-1], ("public", "abcdefghijk"))
        self.assertEqual(self.state(), ["public"])

    def test_after_its_time_a_scheduled_video_is_checked_and_made_public_if_it_isnt(self):
        ys.hold(LINK, "clip", "clip", ts(17), self.path)
        self.no_note()
        self.run_at(ts(5, 10))
        self.assertEqual(self.run_at(ts(17, 10), live=False), "")                       # not checked before +20 min
        self.assertEqual(self.run_at(ts(17, 21), live=None), "unknown")                 # can't tell: later
        self.assertEqual(self.run_at(ts(17, 32), live=False), "public")
        self.assertEqual(self.state(), ["public"])
        ys.hold("https://youtube.com/shorts/bbbbbbbbbbb", "tip", "tip", ts(19, 30), self.path)
        self.run_at(ts(5, 20))
        self.assertEqual(self.run_at(ts(19, 55), live=True), "live")

    def test_still_private_hours_later_is_texted_once_and_given_up(self):
        ys.hold(LINK, "clip", "clip", ts(17), self.path)
        self.no_note()
        self.assertEqual(self.run_at(ts(17, 1), public=RuntimeError("Studio down")), "retry")
        self.assertEqual(self.texts, [])
        self.assertEqual(self.run_at(ts(23, 30), public=RuntimeError("Studio down")), "retry")
        self.assertEqual(self.state(), ["gave_up"])
        self.assertEqual(len(self.texts), 1)
        self.assertEqual(self.run_at(ts(23, 45)), "")

    def test_one_morning_note_lists_the_days_videos(self):
        ys.hold(LINK, "Biplane lands on a street", "clip", ts(17), self.path)
        ys.hold("https://youtube.com/shorts/bbbbbbbbbbb", "You're Driving WRONG", "tip", ts(15), self.path)
        self.run_at(ts(5, 10))
        self.run_at(ts(5, 12))
        self.assertEqual(self.run_at(ts(7, 30)), "")                                    # not before 8
        self.assertEqual(self.run_at(ts(8, 1)), "texted")
        self.assertEqual(self.run_at(ts(9, 0)), "")                                     # once a day
        self.assertEqual(len(self.texts), 1)
        note = self.texts[0]
        self.assertIn("2 videos scheduled", note)
        self.assertIn("3 more not made yet", note)
        self.assertLess(note.index("3:00 PM"), note.index("5:00 PM"))

    def test_old_entries_are_dropped(self):
        ys.hold(LINK, "clip", "clip", ts(17, day=5), self.path)
        st = ys.load(self.path)
        st["videos"][0]["state"] = "live"
        ys.save(st, self.path)
        self.run_at(ts(9))
        self.assertEqual(ys.load(self.path)["videos"], [])


class StatsTests(unittest.TestCase):
    def test_a_scheduled_video_counts_at_the_hour_it_went_public(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "clips.json"
            p.write_text(json.dumps({"videos": [{"youtube": LINK, "title": "t", "made": ts(5), "at": ts(17), "credit": "Zack"}]}))
            with patch.object(yt_stats, "SOURCES", {"clips": p}):
                self.assertEqual(yt_stats._uploads()[0]["made"], ts(17))


class AlreadyScheduledTests(unittest.TestCase):
    def test_a_schedule_an_earlier_try_saved_is_not_set_again(self):
        """12-16: the third try saved 5:00 PM, then ran out of time looking; the next would have set it again."""
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        from worker import guides
        pg, ctx = MagicMock(), MagicMock()
        ctx.pages = [pg]
        vis = pg.locator.return_value.first
        vis.inner_text.return_value = "Visibility\nScheduled"
        with patch("playwright.sync_api.sync_playwright"), patch.object(guides, "_context", return_value=ctx), \
                patch.object(guides, "logged_in", return_value=True), patch.object(guides, "_publish") as publish:
            shown = guides.youtube_schedule("abc", datetime(2026, 12, 16, 17), log=lambda m: None)
        self.assertIn("Scheduled", shown)
        vis.click.assert_not_called()
        publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
