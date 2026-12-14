"""Coloring books for Amazon KDP (worker/coloring_book.py, 12-14): the plan is checked, pages are drawn in batches and
redrawn when the check fails, every page becomes pure black and white at 300 DPI, and the interior and cover PDFs come
out at KDP's sizes (each design on a right-hand page with a blank back)."""
import io
import re
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from worker import coloring_book as cb


def plan_answer(n):
    return {"title": "Cozy Cats Coloring Book for Adults", "subtitle": "50 Bold and Easy Designs",
            "description": "Cute cats in cozy moments.", "keywords": ["cat gifts", "cat gifts", "relaxing coloring"],
            "categories": ["Games & Activities / Coloring Books"], "cover_scene": "a cat in a teacup",
            "scenes": [f"a cat doing thing {i}" for i in range(n)]}


def drawing(seed=0, size=(1024, 1536)):
    im = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(im)
    d.ellipse([200, 300, 800, 1100], outline="black", width=24)
    d.rectangle([300 + seed, 1150, 700, 1400], outline="black", width=24)
    d.point([(50, 50), (51, 50)], fill="black")                         # a stray speck
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def pdf_pages(path):
    data = Path(path).read_bytes()
    return len(re.findall(rb"/Type\s*/Page\b(?!s)", data))


class PlanTests(unittest.TestCase):
    def test_duplicate_scenes_and_keywords_are_dropped(self):
        raw = plan_answer(30)
        raw["scenes"] += raw["scenes"][:5]
        b = cb.clean_plan(raw, 30)
        self.assertEqual(len(b["pages"]), 30)
        self.assertEqual(b["keywords"], ["cat gifts", "relaxing coloring"])
        self.assertTrue(all(p["state"] == "todo" for p in b["pages"]))

    def test_a_short_plan_is_refused(self):
        with self.assertRaises(ValueError):
            cb.clean_plan(plan_answer(10), 30)

    def test_plan_saves_spares_for_failing_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = []
            b = cb.plan("cozy-cats", "cozy cats", 20, ask=lambda p: asked.append(p) or plan_answer(40), root=Path(tmp))
            self.assertIn("The book has 20 designs", asked[0])            # the listing counts designs, not spares
            self.assertEqual(len(b["pages"]), 26)
            self.assertEqual(cb.load("cozy-cats", Path(tmp))["designs"], 20)
            with self.assertRaises(FileExistsError):
                cb.plan("cozy-cats", "x", 20, ask=lambda p: plan_answer(40), root=Path(tmp))

    def test_book_names_are_safe_folder_names(self):
        for bad in ("../etc", "Cozy Cats", ""):
            with self.assertRaises(ValueError):
                cb.book_dir(bad)


class SizeTests(unittest.TestCase):
    def test_pages_are_even_and_at_least_24(self):
        self.assertEqual(cb.page_count(50), 104)
        self.assertEqual(cb.page_count(5), 24)

    def test_cover_wraps_back_spine_front_with_bleed(self):
        w, h = cb.cover_size(104)
        self.assertAlmostEqual(cb.spine_width(104), 0.2342, places=4)
        self.assertAlmostEqual(w, 0.125 * 2 + 8.5 * 2 + 0.2342, places=3)
        self.assertAlmostEqual(h, 11.25)


class CleanTests(unittest.TestCase):
    def test_a_drawing_becomes_pure_black_and_white_filling_the_art_box(self):
        out, stats = cb.clean(Image.open(io.BytesIO(drawing())))
        self.assertEqual(out.mode, "1")
        bw, bh = cb.art_box()
        self.assertTrue(out.width <= bw and out.height <= bh)
        self.assertTrue(out.width == bw or out.height == bh)
        self.assertEqual(cb.numbers_ok(stats), [])

    def test_stray_specks_are_cleared(self):
        out, _ = cb.clean(Image.open(io.BytesIO(drawing())), box=(1024, 1536))
        self.assertEqual(out.convert("L").getpixel((5, 5)), 255)

    def test_shading_and_solid_black_are_caught_by_the_numbers(self):
        grey = Image.new("L", (600, 900), 128)
        ImageDraw.Draw(grey).rectangle([10, 10, 590, 890], outline=0, width=10)
        self.assertTrue(any("grey" in p for p in cb.numbers_ok(cb.clean(grey)[1])))
        black = Image.new("L", (600, 900), 0)
        ImageDraw.Draw(black).rectangle([0, 0, 80, 80], fill=255)
        self.assertTrue(any("black" in p for p in cb.numbers_ok(cb.clean(black)[1])))


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cb.plan("cats", "cats", 6, ask=lambda p: plan_answer(20), root=self.root)
        self.log = []

    def tearDown(self):
        self.tmp.cleanup()

    def codex(self, prompt, names):
        self.prompts.append(prompt)
        return {n: drawing(i) for i, n in enumerate(names)}

    def test_pages_are_drawn_in_batches_and_failed_ones_redrawn(self):
        self.prompts = []
        n = cb.draw("cats", root=self.root, codex=self.codex, log=self.log.append)
        self.assertEqual(n, 6)
        self.assertEqual(len(self.prompts), 2)                       # 4 + 2
        self.assertIn("page001.png", self.prompts[0])
        verdicts = iter([{"ok": False, "problems": ["two heads"]}] + [{"ok": True}] * 10)
        counts = cb.check("cats", root=self.root, looker=lambda im, s: next(verdicts), log=self.log.append)
        self.assertEqual(counts, {"ok": 5, "bad": 1, "unchecked": 0})
        book = cb.load("cats", self.root)
        self.assertEqual(book["pages"][0]["problems"], ["two heads"])
        self.prompts = []
        self.assertEqual(cb.draw("cats", root=self.root, codex=self.codex, log=self.log.append), 1)
        self.assertIn("page001.png", self.prompts[0])

    def test_a_page_nobody_looked_at_stays_drawn(self):
        self.prompts = []
        cb.draw("cats", most=1, root=self.root, codex=self.codex, log=self.log.append)
        self.assertEqual(cb.check("cats", root=self.root, looker=lambda im, s: None, log=self.log.append)["unchecked"], 1)
        self.assertEqual(cb.load("cats", self.root)["pages"][0]["state"], "drawn")

    def test_a_page_is_given_up_after_three_tries(self):
        def fail(prompt, names):
            raise RuntimeError("boom")
        for _ in range(4):
            cb.draw("cats", most=1, root=self.root, codex=fail, log=self.log.append)
        self.assertEqual(cb.load("cats", self.root)["pages"][0]["tries"], 3)

    def test_build_makes_kdp_sized_files(self):
        self.prompts = []
        cb.draw("cats", root=self.root, codex=self.codex, log=self.log.append)
        cb.check("cats", root=self.root, looker=lambda im, s: {"ok": True}, log=self.log.append)
        with self.assertRaises(RuntimeError):
            cb.build("cats", root=self.root, log=self.log.append)          # no cover yet
        cover = Image.new("RGB", (1024, 1536), (240, 200, 170))
        cover.save(self.root / "cats" / "cover_art.png")
        out = cb.build("cats", root=self.root, log=self.log.append)
        self.assertEqual(out["pages"], 24)
        o = Path(out["out"])
        self.assertEqual(pdf_pages(o / "interior.pdf"), 24)
        self.assertEqual(pdf_pages(o / "cover.pdf"), 1)
        self.assertIn(b"/MediaBox [ 0 0 612", (o / "interior.pdf").read_bytes())     # 8.5 in x 72
        text = (o / "listing.txt").read_text()
        self.assertIn("AI content: YES", text)
        self.assertIn("Cozy Cats Coloring Book for Adults", text)


if __name__ == "__main__":
    unittest.main()
