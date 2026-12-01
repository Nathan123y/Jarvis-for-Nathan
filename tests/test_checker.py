import json
import tempfile
import unittest
from pathlib import Path

from worker import checker as ck

NOW = 1_800_000_000.0
H = 3600


def shop_state(products: dict) -> dict:
    """products: {(channel, kind): {product fields}}"""
    channels: dict = {}
    for (ch, kind), p in products.items():
        channels.setdefault(ch, {})[kind] = dict({"shop": 1, "published": True}, **p)
    return {"designs": [{"id": "d1", "slogan": "TINSEL LOST IN Q4", "made": NOW - 50 * H, "channels": channels}]}


class Fixture:
    def __init__(self, files: dict, products: dict = None, youtube: dict = None):
        self.dir = tempfile.TemporaryDirectory()
        self.mem = Path(self.dir.name)
        for name, data in files.items():
            (self.mem / name).write_text(json.dumps(data))
        self.products = products or {}
        self.youtube = youtube or {}
        self.now = NOW
        self.texts, self.announced, self.calls = [], [], []
        self.c = ck.Checker(state_path=self.mem / "checker.json", memory=self.mem, clock=lambda: self.now,
                            product=self.product, youtube=self.yt, token=lambda: "tok",
                            notify=lambda k, t: self.texts.append(t) or "sent",
                            announce=lambda k, t: self.announced.append(t) or "sent",
                            log=lambda m: None, sleep=lambda s: None)

    def product(self, shop, pid, token):
        self.calls.append(pid)
        p = self.products.get(pid, "missing")
        if p == "down":
            raise ck.Unknown("Printify answered 503")
        return None if p == "missing" else p

    def yt(self, vid):
        self.calls.append(vid)
        return self.youtube.get(vid, (False, "YouTube has no such video"))

    def status(self, cid):
        return self.c.load()["claims"][cid]["status"]


class GatherTests(unittest.TestCase):
    def test_listing_claims_skip_the_popup_store_and_unpublished(self):
        st = shop_state({("ebay", "tee"): {"id": "p1", "listed_at": NOW}, ("popup", "tee"): {"id": "p2"},
                         ("tiktok", "hoodie"): {"id": "p3", "published": False}})
        st["designs"][0]["products"] = {"mug": {"id": "p4", "published": True, "shop": 2}}
        claims = ck.listing_claims(st, "Shop")
        self.assertEqual(sorted(c["id"] for c in claims), ["shop:ebay:p1", "shop:etsy:p4"])
        ebay = next(c for c in claims if c["market"] == "ebay")
        self.assertEqual(ebay["what"], "TINSEL LOST IN Q4 tee on eBay")
        self.assertEqual(ebay["at"], NOW)

    def test_video_and_application_claims(self):
        clips = {"videos": [{"title": "Aunt Zola", "youtube": "https://youtube.com/shorts/OSygStywWkM", "made": NOW},
                            {"title": "not uploaded", "youtube": "", "made": NOW}]}
        self.assertEqual([c["ref"]["video"] for c in ck.video_claims(clips, "Clips", "youtube")], ["OSygStywWkM"])
        jobs = {"jobs": {"a": {"id": "a", "company": "Intel", "title": "Intern", "status": "applied", "applied_at": NOW},
                         "b": {"id": "b", "company": "AMD", "status": "manual"}}}
        claims = ck.application_claims(jobs)
        self.assertEqual(len(claims), 1)
        self.assertFalse(claims[0]["replied"])


class CheckerTests(unittest.TestCase):
    def test_listing_with_marketplace_id_is_verified_and_never_checked_again(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "tee"): {"id": "p1", "listed_at": NOW - 3 * H}})},
                    products={"p1": {"external": {"id": "96", "handle": "https://www.ebay.com/itm/96"}}})
        f.c.run_once()
        self.assertEqual(f.status("shop:ebay:p1"), "verified")
        f.now += 2 * H
        f.c.run_once()
        self.assertEqual(f.calls, ["p1"])

    def test_a_link_on_file_needs_no_call(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "tee"): {"id": "p1", "url": "https://ebay.com/itm/1"}})})
        f.c.run_once()
        self.assertEqual(f.status("shop:ebay:p1"), "verified")
        self.assertEqual(f.calls, [])

    def test_tiktok_gets_its_review_time_before_failing(self):
        f = Fixture({"etsy_shop.json": shop_state({("tiktok", "tee"): {"id": "p1", "listed_at": NOW - 10 * H}})},
                    products={"p1": {"external": None}})
        f.c.run_once()
        self.assertEqual(f.status("shop:tiktok:p1"), "waiting")
        f.now += 70 * H
        f.c.run_once()
        rec = f.c.load()["claims"]["shop:tiktok:p1"]
        self.assertEqual(rec["status"], "failed")
        self.assertIn("TikTok Shop never took it", rec["detail"])

    def test_deleted_product_fails_with_the_reason(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "hoodie"): {"id": "gone", "listed_at": NOW - 5 * H}})})
        f.c.run_once()
        rec = f.c.load()["claims"]["shop:ebay:gone"]
        self.assertEqual(rec["status"], "failed")
        self.assertIn("deleted", rec["detail"])

    def test_check_that_cannot_run_changes_nothing(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "tee"): {"id": "p1", "listed_at": NOW - 5 * H}})},
                    products={"p1": "down"})
        f.c.run_once()
        rec = f.c.load()["claims"]["shop:ebay:p1"]
        self.assertEqual(rec["status"], "waiting")
        self.assertIn("503", rec["note"])

    def test_backlog_is_one_summary_and_new_failures_are_texted_together(self):
        old = {("ebay", "hoodie"): {"id": "old", "listed_at": NOW - 20 * H}}
        f = Fixture({"etsy_shop.json": shop_state(old)})
        f.c.run_once()
        self.assertEqual(len(f.announced), 1)
        self.assertIn("1 didn't hold up (1 eBay listings)", f.announced[0])
        self.assertEqual(f.texts, [])
        # something listed after the checker started that never goes live
        f.now += 1 * H
        st = shop_state({**old, ("ebay", "tee"): {"id": "new", "listed_at": f.now}})
        (f.mem / "etsy_shop.json").write_text(json.dumps(st))
        f.c.run_once()
        self.assertEqual(f.texts, [])                       # still inside eBay's grace time
        f.now += 3 * H
        f.c.run_once()
        self.assertEqual(len(f.texts), 1)
        self.assertIn("TINSEL LOST IN Q4 tee on eBay: Printify has deleted", f.texts[0])
        self.assertEqual(len(f.announced), 1)               # the backlog summary went out once only

    def test_texts_wait_while_you_are_at_the_mac(self):
        f = Fixture({"etsy_shop.json": shop_state({})})
        f.c.run_once()                                      # starts and announces nothing (no failures)
        f.c.notify = lambda k, t: f.texts.append(t) or "present"
        f.now += H
        (f.mem / "etsy_shop.json").write_text(json.dumps(shop_state({("ebay", "tee"): {"id": "x", "listed_at": f.now}})))
        f.c.run_once()
        f.now += 3 * H
        f.c.run_once()
        self.assertEqual(len(f.c.load()["outbox"]), 1)      # tried, you were at the Mac: kept
        f.c.notify = lambda k, t: f.texts.append(t) or "sent"
        f.now += 10 * 60
        f.c.run_once()
        self.assertEqual(f.c.load()["outbox"], [])

    def test_a_failure_that_goes_through_late_is_verified(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "tee"): {"id": "p1", "listed_at": NOW - 5 * H}})},
                    products={"p1": {"external": None}})
        f.c.run_once()
        self.assertEqual(f.status("shop:ebay:p1"), "failed")
        f.products["p1"] = {"external": {"id": "9"}}
        f.now += ck.RECHECK_FAILED
        f.c.run_once()
        self.assertEqual(f.status("shop:ebay:p1"), "verified")

    def test_youtube_and_internships(self):
        clips = {"videos": [{"title": "ok", "youtube": "https://youtube.com/shorts/AAAAAAAAAAA", "made": NOW - 5 * H},
                            {"title": "private", "youtube": "https://youtube.com/shorts/BBBBBBBBBBB", "made": NOW - 5 * H}]}
        jobs = {"jobs": {"a": {"id": "a", "company": "Intel", "title": "x", "status": "applied", "applied_at": NOW - 72 * H},
                         "b": {"id": "b", "company": "AMD", "title": "y", "status": "applied", "applied_at": NOW - 72 * H,
                               "replies": [{"kind": "received"}]}}}
        f = Fixture({"clips.json": clips, "internships.json": jobs},
                    youtube={"AAAAAAAAAAA": (True, ""), "BBBBBBBBBBB": (False, "it's private on YouTube")})
        f.c.run_once()
        self.assertEqual(f.status("clips:yt:AAAAAAAAAAA"), "verified")
        self.assertEqual(f.status("clips:yt:BBBBBBBBBBB"), "failed")
        self.assertEqual(f.status("internships:a"), "failed")
        self.assertEqual(f.status("internships:b"), "verified")

    def test_old_claims_are_left_alone(self):
        f = Fixture({"etsy_shop.json": shop_state({("ebay", "tee"): {"id": "p1", "listed_at": NOW - 60 * 86400}})})
        f.c.run_once()
        self.assertEqual(f.c.load()["claims"], {})

    def test_failure_text_counts_when_there_are_many(self):
        items = [{"crew": "Shop", "what": f"x{i}", "detail": "TikTok Shop never took it", "market": "tiktok"} for i in range(9)]
        text = ck.failure_text(items)
        self.assertIn("9 things", text)
        self.assertIn("9 TikTok Shop listings", text)
        self.assertNotIn("x3", text)


if __name__ == "__main__":
    unittest.main()
