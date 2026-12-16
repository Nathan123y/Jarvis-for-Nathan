"""The worker is in the background while someone is at the Mac and at full speed while nobody is."""
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from worker import step_aside as sa


class StepAsideTests(unittest.TestCase):
    def setUp(self):
        self.idle, self.ac, self.film, self.switched, self.lines = 5000.0, True, False, [], []
        self.s = sa.StepAside(self.lines.append, idle=lambda: self.idle, screen=lambda: self.film,
                              power=lambda: {"ac": self.ac}, family=lambda pid: [pid, 777],
                              switch=lambda pid, on: self.switched.append((pid, on)) or True)

    def test_full_speed_only_while_nobody_is_there(self):
        self.assertFalse(self.s.wanted())
        self.idle = sa.IDLE_S - 1
        self.assertTrue(self.s.wanted())                                   # the keyboard was just used
        self.idle, self.film = 5000.0, True
        self.assertTrue(self.s.wanted())                                   # watching something
        self.film, self.ac = False, False
        self.assertTrue(self.s.wanted())                                   # on battery
        self.ac = None
        self.assertTrue(self.s.wanted())                                   # can't tell

    def test_it_stays_in_the_background_when_it_cant_tell(self):
        def broken():
            raise OSError("no window server")
        self.s.idle = broken
        self.assertTrue(self.s.check())

    def test_everything_it_started_is_switched_once_per_change(self):
        self.idle = 0.0
        self.s.check()
        self.s.check()
        self.assertEqual(self.switched, [(os.getpid(), True), (777, True)])
        self.assertEqual(self.lines, [])                                   # starting in the background isn't news
        self.idle = 5000.0
        self.s.check()
        self.assertEqual(self.switched[2:], [(os.getpid(), False), (777, False)])
        self.idle = 1.0
        self.s.check()
        self.assertEqual(self.switched[4:], [(os.getpid(), True), (777, True)])
        self.assertEqual(len(self.lines), 2)

    def test_the_screen_is_in_use_unless_macos_says_it_isnt(self):
        for said, used in (("   PreventUserIdleDisplaySleep    0\n", False), ("   PreventUserIdleDisplaySleep    1\n", True), ("", True)):
            with patch.object(sa.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, said, "")):
                self.assertEqual(sa.screen_in_use(), used)

    @unittest.skipUnless(sys.platform == "darwin", "macOS priorities")
    def test_a_running_job_goes_down_and_comes_back_up(self):
        job = subprocess.Popen(["sleep", "30"])
        pri = lambda: int(subprocess.run(["ps", "-o", "pri=", "-p", str(job.pid)], capture_output=True, text=True).stdout)
        try:
            self.assertIn(job.pid, sa.family(os.getpid()))
            sa.set_background(job.pid, True)
            time.sleep(.3)
            low = pri()
            sa.set_background(job.pid, False)
            time.sleep(.3)
            self.assertLess(low, 10)
            self.assertGreater(pri(), low)
        finally:
            job.kill()
            job.wait()


if __name__ == "__main__":
    unittest.main()
