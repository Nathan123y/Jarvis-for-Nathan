import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.imessage import Text
from worker import text_commands as tc

ME = "4085550100"


def msg(rowid, text, at, from_me=False, chat="+14085550100", group=False):
    return Text(rowid=rowid, handle=chat, name="You", text=text, at=at, from_me=from_me, chat="", service="iMessage",
                chat_id=chat, group=group)


class Thread:
    def __init__(self):
        self.d = tempfile.TemporaryDirectory()
        self.rows, self.sent, self.asked = [], [], []
        self.now = 1_800_000_000.0
        self.t = tc.TextCommands(state_path=Path(self.d.name) / "s.json", clock=lambda: self.now,
                                 fetch=self.fetch, latest=lambda: 100, me=lambda: ME, send=self.sent.append,
                                 respond=self.respond, log=lambda m: None, ack_after=60)

    def fetch(self, rowid):
        new = [r for r in self.rows if r.rowid > rowid]
        return new, max([rowid] + [r.rowid for r in self.rows])

    def respond(self, text, history):
        self.asked.append((text, list(history)))
        return f"**Answer** to {text}"


class TextCommandTests(unittest.TestCase):
    def test_first_run_starts_from_now(self):
        th = Thread()
        th.rows = [msg(90, "old question", th.now)]
        self.assertEqual(th.t.poll(), 0)
        self.assertEqual(th.t.load()["cursor"], 100)

    def test_a_text_to_yourself_is_answered_once_and_jarvis_texts_are_ignored(self):
        th = Thread()
        th.t.poll()
        th.rows = [msg(101, "how did the bots do", th.now, from_me=True),
                   msg(102, "how did the bots do", th.now + 1),                 # the received copy of the same text
                   msg(103, "JARVIS: 🛍️ Just listed: a tee", th.now + 2),
                   msg(104, "hey", th.now, chat="+14155550199"),                # someone else
                   msg(105, "group chat", th.now, group=True),
                   msg(106, "[attachment]", th.now)]
        self.assertEqual(th.t.poll(), 1)
        self.assertEqual([a[0] for a in th.asked], ["how did the bots do"])
        self.assertEqual(th.sent, ["Answer to how did the bots do"])           # markdown stripped
        self.assertEqual(th.t.load()["cursor"], 106)
        self.assertEqual(th.t.poll(), 0)

    def test_follow_ups_get_the_earlier_exchange(self):
        th = Thread()
        th.t.poll()
        th.rows = [msg(101, "any sales", th.now)]
        th.t.poll()
        th.now += 120
        th.rows.append(msg(102, "and yesterday?", th.now))
        th.t.poll()
        history = th.asked[-1][1]
        self.assertEqual(history[0]["text"], "any sales")

    def test_the_same_words_later_are_a_new_command(self):
        th = Thread()
        th.t.poll()
        th.rows = [msg(101, "status", th.now)]
        th.t.poll()
        th.now += 120
        th.rows.append(msg(102, "status", th.now))
        th.t.poll()
        self.assertEqual(len(th.asked), 2)

    def test_quick_commands(self):
        self.assertIsNotNone(tc.quick_command("Status"))
        self.assertIsNotNone(tc.quick_command("kill off."))
        self.assertIsNone(tc.quick_command("what's the status of the shop"))
        self.assertIn("Text me anything", tc.quick_command("help")())

    def test_answer_falls_back_to_gemini_when_claude_cannot(self):
        with mock.patch.object(tc, "claude_answer", side_effect=RuntimeError("limit")), \
                mock.patch.object(tc, "gemini_answer", return_value="Up $12, sir.") as g:
            self.assertEqual(tc.answer("how did the bots do", [], log=lambda m: None), "Up $12, sir.")
            g.assert_called_once()

    def test_plain_strips_markdown_and_caps_length(self):
        out = tc.plain("## Today\n- **two** sales\n- `one` refund\n" + "x" * 2000)
        self.assertTrue(out.startswith("Today\n• two sales\n• one refund"))
        self.assertLessEqual(len(out), tc.REPLY_MAX)

    def test_claude_is_boxed_in(self):
        self.assertNotIn("Read", tc.ALLOWED)                # reading only inside its working folders
        self.assertFalse(any(a.startswith("Bash(python3 -m worker:") for a in tc.ALLOWED))   # no restart/install/campaign
        for secret in ("Read(./config/api_keys.json)", "Read(**/.env*)", "Read(**/*cookie*)"):
            self.assertIn(secret, tc.DENIED)

    def test_settings_never_touch_secrets(self):
        saved = {}
        with mock.patch("memory.config_manager.get_plugin_config", return_value={"token": "abc", "ebay": True}), \
                mock.patch("memory.config_manager.save_plugin_config", side_effect=lambda ns, v: saved.update(v)):
            self.assertNotIn("abc", tc.setting(["printify"]))
            self.assertIn("looks like a secret", tc.setting(["printify", "token", "x"]))
            self.assertIn("true -> false", tc.setting(["etsy_shop", "ebay", "false"]))
        self.assertEqual(saved, {"ebay": False})


if __name__ == "__main__":
    unittest.main()
