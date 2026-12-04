import unittest
from unittest import mock

from core import samsung_tv as tv
from plugins import tv as tv_plugin
from worker import tv_browser


class SamsungTVTests(unittest.TestCase):
    def test_mac_compare_ignores_missing_leading_zeros(self):
        self.assertEqual(tv._norm_mac("4:e8:b9:3f:e0:9e"), "04:e8:b9:3f:e0:9e")

    def test_arp_finds_the_tv_by_mac(self):
        out = ("? (192.168.10.30) at 4:e8:b9:3f:e0:9e on en0 ifscope [ethernet]\n"
               "? (192.168.10.77) at d4:9d:c0:ce:62:4d on en0 ifscope [ethernet]\n")
        with mock.patch("subprocess.run") as run:
            run.return_value.stdout = out
            self.assertEqual(tv._arp_host("d4:9d:c0:ce:62:4d"), "192.168.10.77")

    def test_app_lookup_prefers_exact_name_over_partial(self):
        listed = [{"appId": "3201707014489", "name": "YouTube TV"},
                  {"appId": "111299001912", "name": "YouTube"}]
        with mock.patch.object(tv, "apps", return_value=listed):
            self.assertEqual(tv.find_app("youtube")[0], "111299001912")
            self.assertEqual(tv.find_app("youtube tv")[0], "3201707014489")
            self.assertEqual(tv.find_app("spotify")[0], tv.KNOWN_APPS["spotify"])


class TVPluginTests(unittest.TestCase):
    def test_site_names_become_urls_and_phrases_do_not(self):
        self.assertEqual(tv_plugin._site_url("netflix.com"), "https://netflix.com")
        self.assertEqual(tv_plugin._site_url("http://x.org/a"), "http://x.org/a")
        self.assertEqual(tv_plugin._site_url("the weather"), "")

    def test_searches_go_to_google(self):
        self.assertEqual(tv_plugin._google("lakers score"), "https://www.google.com/search?q=lakers+score")

    def test_youtube_ids(self):
        self.assertEqual(tv_plugin._yt_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1"), "dQw4w9WgXcQ")
        self.assertEqual(tv_plugin._yt_id("https://youtu.be/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(tv_plugin._yt_id("https://example.com/watch?v=x"))


class TVBrowserTests(unittest.TestCase):
    def test_address_bar_text_becomes_a_site_or_a_google_search(self):
        self.assertEqual(tv_browser.to_url("espn.com"), "https://espn.com")
        self.assertEqual(tv_browser.to_url("https://x.org/a?b=1"), "https://x.org/a?b=1")
        self.assertEqual(tv_browser.to_url("lakers score"), "https://www.google.com/search?q=lakers+score")
        self.assertEqual(tv_browser.to_url("node.js tutorial"), "https://www.google.com/search?q=node.js+tutorial")

    def test_only_the_tv_and_this_mac_may_connect(self):
        tv_browser._tv.update(ip="192.168.10.61", at=10**12)
        self.assertTrue(tv_browser.allowed("127.0.0.1"))
        self.assertTrue(tv_browser.allowed("192.168.10.61"))
        with mock.patch("core.samsung_tv.host", return_value="192.168.10.61"):
            self.assertFalse(tv_browser.allowed("192.168.10.163"))
        self.assertFalse(tv_browser.allowed(None))

    def test_the_tv_page_stays_old_browser_safe(self):
        js = tv_browser.TV_PAGE.split("<script>")[1]
        for modern in ("=>", "?.", "??", "async ", "await ", "`"):
            self.assertNotIn(modern, js)


if __name__ == "__main__":
    unittest.main()
