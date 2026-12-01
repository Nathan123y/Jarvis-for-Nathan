"""worker/low_priority.py: the bots' ffmpeg and upload Chrome run at utility priority."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker import low_priority, social_gate, viral


class LowPriorityTests(unittest.TestCase):
    def test_ffmpeg_goes_through_the_wrapper_and_still_works(self):
        path = viral.ffmpeg()
        self.assertIn("jarvis-low-priority", path)
        self.assertIn("taskpolicy -c utility", Path(path).read_text())
        out = subprocess.run([path, "-hide_banner", "-version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0)
        self.assertIn("ffmpeg version", out.stdout)

    def test_no_taskpolicy_means_the_plain_command(self):
        with patch.object(low_priority, "TASKPOLICY", "/nonexistent/taskpolicy"):
            self.assertEqual(low_priority.prefix(), [])
            self.assertEqual(low_priority.wrap("/x/ffmpeg"), "/x/ffmpeg")

    def test_account_chrome_launches_at_utility_priority(self):
        with tempfile.TemporaryDirectory() as d, patch.object(social_gate.subprocess, "Popen") as popen, \
                patch.object(social_gate, "_alive", return_value=True):
            social_gate.launch(Path(d) / "profile")
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[:4], ["/usr/sbin/taskpolicy", "-c", "utility", social_gate.CHROME])


if __name__ == "__main__":
    unittest.main()
