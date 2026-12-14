"""One stretch of a walkthrough judged "not clean gameplay" (a cutscene, a menu, or flash-lite standing in while flash
is busy) banned the whole video for good: YDNs_sPEcJc (11 tips made from it) on 12-09 and 0XRBBLuuFB4 (4 tips) on
12-13. A video that has already given tips now only loses that stretch; an untried one is still dropped."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker import tips

SOURCES = [{"id": "proven", "title": "Walkthrough we've used", "duration": 3600, "views": 9},
           {"id": "fresh", "title": "Walkthrough never tried", "duration": 3600, "views": 8}]


def _scout(st_edit, verdicts):
    """Runs one scout over SOURCES, each look answered from verdicts[video id]; returns the saved state."""
    def watch(url, a, b, prompt, detail=False, log=print):
        return verdicts[url.rsplit("=", 1)[-1]]

    with tempfile.TemporaryDirectory() as d:
        with patch.object(tips, "STATE", Path(d) / "tips.json"), patch.object(tips, "watch", side_effect=watch), \
                patch.object(tips, "find_sources", return_value=SOURCES), \
                patch.object(tips, "settings", return_value=dict(tips.settings(), max_looks=2)):
            st = tips.load()
            st["sources"], st["sources_day"] = SOURCES, tips.datetime.now().date().isoformat()
            st_edit(st)
            tips.save(st)
            tips.scout(lambda m: None, want=1)
            return tips.load()


class ProvenSourceTests(unittest.TestCase):
    UNCLEAN = {"is_game": False, "commentary": False, "moments": []}

    def test_a_video_we_made_tips_from_only_loses_the_stretch(self):
        def used_before(st):
            st["used"] = [{"lesson": "old tip", "source": "proven", "start": 100, "at": 0}]
        st = _scout(used_before, {"proven": self.UNCLEAN, "fresh": self.UNCLEAN})
        self.assertNotIn("proven", st["bad"])
        self.assertEqual(len(st["scouted"]["proven"]), 1)      # that stretch isn't watched again
        self.assertIn("fresh", st["bad"])                       # an untried video is still dropped on its first look

    def test_a_video_with_moments_still_waiting_counts_as_proven(self):
        def waiting(st):
            st["moments"] = [{"source": "proven", "start": 50, "end": 90, "lesson": "waiting tip", "score": 8}]
        st = _scout(waiting, {"proven": {"is_game": True, "commentary": True, "moments": []}, "fresh": self.UNCLEAN})
        self.assertNotIn("proven", st["bad"])
        self.assertEqual([m["source"] for m in st["moments"]], ["proven"])   # its waiting moment is kept


if __name__ == "__main__":
    unittest.main()
