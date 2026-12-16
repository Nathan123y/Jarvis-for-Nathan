"""The GTA channel follows what works: uploads that hand Chrome the file, tips that aren't lost, clips ranked by
how each streamer's clips have done at the hour they went up."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from worker import clip_scout, clips
from worker import guides as g
from worker import social_gate as gate
from worker import tips, yt_stats

DAY = 86400


class AttachTests(unittest.TestCase):
    def test_chrome_is_joined_as_a_local_browser_so_uploads_go_by_path(self):
        p = MagicMock()
        gate.attach(p, 9333)
        p.chromium.connect_over_cdp.assert_called_once_with("http://127.0.0.1:9333", timeout=60000, is_local=True)

    def test_an_old_playwright_without_is_local_still_connects(self):
        p = MagicMock()
        p.chromium.connect_over_cdp.side_effect = [TypeError("unexpected keyword 'is_local'"), "browser"]
        self.assertEqual(gate.attach(p, 9333), "browser")
        self.assertEqual(p.chromium.connect_over_cdp.call_args.kwargs, {"timeout": 60000})


class LinkTests(unittest.TestCase):
    def test_the_video_link_is_read_from_the_dialog_and_is_empty_while_its_missing(self):
        pg = MagicMock()
        pg.locator.return_value.first.get_attribute.return_value = "https://youtube.com/shorts/abcdefghijk"
        self.assertEqual(g._video_link(pg), "https://youtube.com/shorts/abcdefghijk")
        pg.locator.return_value.first.get_attribute.side_effect = TimeoutError("not there yet")
        self.assertEqual(g._video_link(pg), "")


class AnswerTests(unittest.TestCase):
    def test_a_bare_list_of_shots_becomes_the_object_asked_for(self):
        raw = tips.answer('[{"start": 1, "end": 4, "what": "a"}, {"start": 4, "end": 9, "what": "b"}]', "shots")
        self.assertEqual([s["what"] for s in raw["shots"]], ["a", "b"])

    def test_an_object_in_a_list_or_in_a_code_fence_is_unwrapped(self):
        self.assertEqual(tips.answer('[{"shots": [], "facts": ["x"]}]', "shots"), {"shots": [], "facts": ["x"]})
        self.assertEqual(tips.answer('```json\n{"is_game": false}\n```', "moments"), {"is_game": False})


class TipMomentTests(unittest.TestCase):
    def test_a_moment_that_cant_be_cut_is_dropped_and_the_next_one_is_used(self):
        with tempfile.TemporaryDirectory() as d:
            moments = [{"source": "v1", "start": 10, "end": 40, "lesson": "first", "title": "First", "url": "u1", "score": 9},
                       {"source": "v2", "start": 50, "end": 90, "lesson": "second", "title": "Second", "url": "u2", "score": 8}]

            def detail(m, log):
                if m["lesson"] == "first":
                    raise RuntimeError("Gemini's shot list of the moment is too thin (0 shots)")
                return {"a": 44.0, "b": 96.0, "shots": [], "facts": [], "doubts": []}

            class Stop(Exception):
                pass
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "detail", side_effect=detail), patch.object(tips, "write_script", side_effect=Stop):
                st = tips.load()
                st["moments"] = moments
                tips.save(st)
                with self.assertRaises(Stop):                   # it got as far as writing the script: a moment was chosen
                    tips.make({}, lambda m: None)
                st = tips.load()
                self.assertEqual(st["moments"], [])
                self.assertEqual([u["lesson"] for u in st["used"]], ["first", "second"])
                job = next((Path(d) / "work").iterdir())
                self.assertEqual(json.loads((job / "moment.json").read_text())["moment"]["lesson"], "second")

    def test_when_no_waiting_moment_can_be_cut_the_tip_is_tried_again_later(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(g, "WORK", Path(d) / "work"), \
                    patch.object(tips, "detail", side_effect=RuntimeError("too thin")):
                st = tips.load()
                st["moments"] = [{"source": "v1", "start": 10, "end": 40, "lesson": "only", "title": "Only", "url": "u", "score": 9}]
                tips.save(st)
                with self.assertRaises(g.Busy):
                    tips.make({}, lambda m: None)
                self.assertEqual(tips.load()["moments"], [])


class BacklogTests(unittest.TestCase):
    def _tip(self, d, name, **more):
        f = Path(d) / name
        f.write_bytes(b"video")
        return dict({"kind": "tip", "path": str(f), "title": name, "made": time.time() - 3600}, **more)

    def test_only_a_made_tip_that_never_reached_youtube_waits(self):
        with tempfile.TemporaryDirectory() as d:
            lost = self._tip(d, "lost.mp4", posted=False, link="")
            st = {"videos": [self._tip(d, "up.mp4", posted=True, link="https://youtube.com/shorts/x"),
                             self._tip(d, "checking.mp4", posted=False, link="", on_channel=True),
                             self._tip(d, "twice.mp4", posted=False, link="", fails=2),
                             self._tip(d, "old.mp4", posted=False, link="", made=time.time() - 9 * DAY),
                             dict(self._tip(d, "gone.mp4", posted=False, link=""), path=str(Path(d) / "nope.mp4")),
                             dict(self._tip(d, "clipish.mp4", posted=False, link=""), kind="short"), lost]}
            self.assertEqual(g.waiting_tip(st)["path"], lost["path"])
            self.assertIsNone(g.waiting_tip(dict(st, pending={"rec": {"path": lost["path"]}})))   # being retried right now

    def test_the_waiting_tip_goes_out_at_the_next_tip_time_instead_of_a_new_one(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = dict(g.DEFAULTS, start_date="2026-12-01", time="", short_times="", tip_times="15:00,19:30",
                       schedule_ahead=False)
            lost = self._tip(d, "lost.mp4", posted=False, link="")
            with patch.object(g, "STATE", Path(d) / "guides.json"), patch.object(g, "settings", lambda: cfg), \
                    patch.object(tips, "make", side_effect=AssertionError("no new tip should be made")), \
                    patch.object(tips, "top_up", return_value=0), \
                    patch.object(g.GuideService, "deliver", return_value="posted") as deliver:
                st = g.wv.load_state(g.STATE)
                st["videos"] = [lost]
                g.wv.save_state(st, g.STATE)
                svc = g.GuideService(log=lambda m: None)
                self.assertEqual(svc.run_once(datetime(2026, 12, 7, 15, 2)), "posted")
                self.assertEqual(deliver.call_args.args[0]["path"], lost["path"])
                self.assertEqual(g.wv.load_state(g.STATE)["tip_slots"], {"2026-12-07": ["15:00"]})
                self.assertEqual(svc.run_once(datetime(2026, 12, 7, 15, 4)), "")       # the time is used

    def test_no_follow_up_shorts_are_queued_while_narrated_shorts_are_off(self):
        with tempfile.TemporaryDirectory() as d:
            stats = {"abc": {"kind": "clip", "title": "Biplane", "views": 928, "made": time.time() - DAY}}
            with patch.object(g, "STATE", Path(d) / "guides.json"):
                off = dict(g.DEFAULTS, followups=2, followup_views=500, short_times="")
                self.assertEqual(g.queue_followups(off, lambda m: None, stats), [])
                self.assertFalse(g.wv.load_state(g.STATE).get("short_queue"))
                on = dict(off, short_times="12:00")
                self.assertEqual(len(g.queue_followups(on, lambda m: None, stats)), 2)


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        now = datetime(2026, 12, 7, 11, 0).timestamp()
        self.now = now

        def at(days_ago, hour):
            return datetime.fromtimestamp(now - days_ago * DAY).replace(hour=hour, minute=3).timestamp()
        vids, clip_list = {}, []
        rows = [("win", 17, 900), ("win", 17, 1200), ("win", 12, 40), ("lucky", 17, 300), ("lucky", 12, 2), ("lucky", 12, 3),
                ("dud", 17, 4), ("dud", 12, 1), ("dud", 0, 2), ("mid", 12, 5), ("mid", 0, 4), ("mid", 17, 250)]
        for i, (who, hour, views) in enumerate(rows):
            vid = f"vid{i:08d}"
            made = at(3 + i % 5, hour)
            vids[vid] = {"id": vid, "title": f"t{i}", "kind": "clip", "made": made, "views": views}
            clip_list.append({"title": f"t{i}", "credit": who.upper() if who == "win" else who, "made": made,
                              "youtube": f"https://youtube.com/shorts/{vid}"})
        vids["young000000"] = {"id": "young000000", "title": "new", "kind": "clip", "made": now - 3600, "views": 0}
        clip_list.append({"title": "new", "credit": "win", "made": now - 3600, "youtube": "https://youtube.com/shorts/young000000"})
        (d / "yt_stats.json").write_text(json.dumps({"at": now, "videos": vids}))
        (d / "clips.json").write_text(json.dumps({"videos": clip_list}))
        self.patches = [patch.object(yt_stats, "CACHE", d / "yt_stats.json"),
                        patch.object(yt_stats, "SOURCES", {"clips": d / "clips.json", "guides": d / "guides.json"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_a_streamer_is_scored_against_other_clips_of_the_same_hour(self):
        sc = yt_stats.streamer_scores(self.now)
        self.assertGreater(sc["win"], sc["mid"])                # credit is matched whatever its capitals
        self.assertGreater(sc["mid"], sc["dud"])
        self.assertGreater(sc["win"], 0)
        self.assertLess(sc["dud"], 0)
        # one 5 PM clip with 300 views is ordinary for 5 PM: it doesn't put "lucky" above the rest
        self.assertLess(sc["lucky"], sc["win"])

    def test_a_clip_too_new_to_judge_isnt_counted_unless_its_already_a_hit(self):
        self.assertNotIn("young000000", {r["id"] for r in yt_stats.judged(self.now)})
        cache = json.loads(yt_stats.CACHE.read_text())
        cache["videos"]["young000000"]["views"] = 500
        yt_stats.CACHE.write_text(json.dumps(cache))
        self.assertIn("young000000", {r["id"] for r in yt_stats.judged(self.now)})

    def test_the_hours_report_counts_hits_per_hour(self):
        by = {h: (n, hits) for h, n, hits, mid in yt_stats.hours_report(self.now)}
        self.assertEqual(by[17], (5, 4))
        self.assertEqual(by[12][1], 0)

    def test_nothing_saved_means_no_scores(self):
        yt_stats.CACHE.unlink()
        self.assertEqual(yt_stats.streamer_scores(self.now), {})


class RankTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.d = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def _clip(self, name, age=0):
        f = self.d / name
        f.write_bytes(b"x")
        os.utime(f, (time.time() - age, time.time() - age))
        return f

    def test_live_first_then_the_streamers_who_do_best_then_oldest(self):
        files = [self._clip("@dud live-v1-10.mp4", 500), self._clip("@win live-v2-10.mp4", 100), self._clip("@win live-v2-90.mp4", 50),
                 self._clip("@new live-v3-10.mp4", 300), self._clip("@win yt-abc-10.mp4", 900)]
        order = clips.ranked(files, {"win": .5, "dud": -.2})
        self.assertEqual([f.name for f in order], ["@win live-v2-10.mp4", "@win live-v2-90.mp4", "@new live-v3-10.mp4",
                                                   "@dud live-v1-10.mp4", "@win yt-abc-10.mp4"])

    def test_no_scores_keeps_the_old_order(self):
        files = [self._clip("@a yt-1.mp4"), self._clip("@b live-v1-1.mp4"), self._clip("@c live-v2-1.mp4")]
        self.assertEqual([f.name for f in clips.ranked(files, {})], ["@b live-v1-1.mp4", "@c live-v2-1.mp4", "@a yt-1.mp4"])

    def test_the_top_clip_is_kept_for_the_best_time(self):
        files = [self._clip("@dud live-v1-10.mp4"), self._clip("@win live-v2-10.mp4")]
        held = clips.ranked(files, {"win": .5, "dud": -.2}, hold_best=True)
        self.assertEqual([f.name for f in held], ["@dud live-v1-10.mp4", "@win live-v2-10.mp4"])
        self.assertEqual(clips.ranked(files[1:], {"win": .5}, hold_best=True), files[1:])      # the only clip still goes out

    def test_the_best_clip_is_held_only_until_the_best_time_has_gone_out(self):
        cfg = dict(clips.DEFAULTS, times="17:00,18:00,19:00", best_time="17:00")
        midnight, five, six = (datetime(2026, 12, 7, h, 5) for h in (0, 17, 18))
        self.assertTrue(clips.holding_best(cfg, [], [], midnight))                  # a live moment posted after midnight
        self.assertFalse(clips.holding_best(cfg, [], ["17:00"], five))              # the best time itself
        self.assertFalse(clips.holding_best(cfg, ["17:00"], ["18:00"], six))
        self.assertFalse(clips.holding_best(cfg, [], ["18:00"], six))               # 5 PM was missed: nothing to wait for
        self.assertFalse(clips.holding_best(dict(cfg, best_time=""), [], [], midnight))
        self.assertFalse(clips.holding_best(dict(cfg, best_time="16:00"), [], [], midnight))   # not one of the times


class ScoutOrderTests(unittest.TestCase):
    def test_winners_are_looked_at_first(self):
        self.assertEqual(clip_scout.by_record(["xqc", "kaicenat", "zackrawrr", "@Agent00"], {"zackrawrr": .5, "agent00": .2, "xqc": -.2}),
                         ["zackrawrr", "@Agent00", "kaicenat", "xqc"])

    def test_a_winner_has_room_in_an_inbox_full_of_weaker_clips(self):
        scores, waiting = {"win": .5, "dud": -.2}, [-.2] * 24
        self.assertEqual(clip_scout.live_room("dud", scores, waiting, 12), 0)
        self.assertEqual(clip_scout.live_room("someone-new", scores, waiting, 12), 12)   # still under three times the stock
        self.assertEqual(clip_scout.live_room("win", scores, waiting, 12), 12)
        self.assertEqual(clip_scout.live_room("win", scores, [-.2] * 36, 12), 0)         # the inbox is never past 3x stock
        self.assertEqual(clip_scout.live_room("win", scores, [.5] * 24, 12), 0)          # full of clips just as good

    def _taps(self, waiting, room=None, used=0):
        """One taps_look at a YouTube streamer who is live in the game, with two loud moments recorded."""
        cfg = dict(clip_scout.DEFAULTS, kick="", youtube="@TypicalGamer", stock=12, live_per_look=2, live_taps=4)
        sc = clip_scout.Scout.__new__(clip_scout.Scout)
        sc.log, sc.taps = (lambda m: None), {}
        tap = MagicMock(levels={}, heard=-1e9)
        tap.alive.return_value = True
        tap.pieces.return_value = [Path("a.ts"), Path("b.ts")]
        sc.taps["youtube-TypicalGamer"] = tap
        cut = []
        with patch.object(clip_scout, "details", return_value={"live_status": "is_live", "title": "GTA 6 day 3", "id": "x"}), \
                patch.object(clip_scout, "loudness", return_value=[0.0]), \
                patch.object(clip_scout, "tap_moments", return_value=[(0, 1, 0, 20, 100), (0, 1, 5, 20, 400)]), \
                patch.object(clip_scout, "tap_cut", side_effect=lambda files, off, length, dest: cut.append(dest)), \
                patch.object(clip_scout, "write_note"), \
                patch.object(clips, "streamer_scores", return_value={"typicalgamer": .21, "ludwig": .1}):
            got = sc.taps_look(cfg, ["GTA 6"], room, waiting=waiting, used=used)
        return got, cut

    def test_a_youtube_winner_has_room_in_an_inbox_full_of_weaker_clips(self):
        """12-10 night: 24 ludwig clips waited (stock 12 x 2), so TypicalGamer's 8 recorded hours gave nothing."""
        got, cut = self._taps([.1] * 24)
        self.assertEqual(got, 2)
        self.assertEqual(len(cut), 2)

    def test_a_youtube_streamer_still_stops_at_three_times_the_stock(self):
        self.assertEqual(self._taps([.1] * 35)[0], 1)
        self.assertEqual(self._taps([.1] * 36)[0], 0)
        self.assertEqual(self._taps([.1] * 24, used=11)[0], 1)                     # Twitch took most of the room

    def test_a_bot_check_stops_the_pass_and_rests_youtube(self):
        cfg = dict(clip_scout.DEFAULTS, youtube="@TypicalGamer", youtube_search="", stock=12)
        videos = [{"id": f"v{i}", "title": "GTA 6", "view_count": 9, "duration": 600} for i in range(5)]
        asked, state = [], {}

        def no(url):
            asked.append(url)
            raise RuntimeError("ERROR: [youtube] v0: Sign in to confirm you\u2019re not a bot. This helps protect")
        sc = clip_scout.Scout.__new__(clip_scout.Scout)
        sc.log, sc.taps = (lambda m: None), {}
        with tempfile.TemporaryDirectory() as d, patch.object(clips, "INBOX", Path(d)), \
                patch.object(clips, "inbox", return_value=[]), patch.object(clip_scout, "details", side_effect=no), \
                patch.object(clip_scout, "listing", return_value=videos), patch.object(clip_scout, "video_ok", return_value=True), \
                patch.object(sc, "twitch", return_value=0) as twitch, patch.object(sc, "kick", return_value=0), \
                patch.object(clip_scout.wv, "load_state", side_effect=lambda p: dict(state)), \
                patch.object(clip_scout.wv, "save_state", side_effect=lambda st, p: state.update(st)):
            start = datetime(2026, 12, 16, 6).timestamp()
            sc.run(cfg, start)
            self.assertEqual(len(asked), 1)                                        # not the other four
            sc.run(cfg, start + 3600)
            self.assertEqual(len(asked), 1)
            self.assertEqual(twitch.call_count, 4)                                 # the other sites go on
            sc.run(cfg, start + clip_scout.BOT_REST_H * 3600)
            self.assertEqual(len(asked), 2)

    def test_a_fixed_room_is_kept(self):
        self.assertEqual(self._taps([], room=1)[0], 1)


if __name__ == "__main__":
    unittest.main()
