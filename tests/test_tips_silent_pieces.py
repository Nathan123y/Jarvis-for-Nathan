"""A tip whose downloaded footage has sound for only part of its length (12-13 05:44: 44 s of sound in 105 s of video)
failed for good: the pieces cut after the sound stopped had no sound track, and the final mix's [0:a] matched nothing
("ffmpeg couldn't build the tip Short"). Each piece now carries the game sound padded with silence."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from worker import tips
from worker import viral as wv


def _streams(path: Path) -> str:
    return subprocess.run([wv.ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr


class SilentPieceTests(unittest.TestCase):
    def test_a_piece_cut_after_the_sound_stops_still_has_a_sound_track(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "footage.mp4"                           # 6 s of video, sound for the first 2 s only
            subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=6",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-preset", "ultrafast",
                            "-c:a", "aac", str(src)], check=True, capture_output=True)
            pieces = []
            for i, at in enumerate((0.5, 3.5)):                # one with sound, one from after it stopped
                out = d / f"{i:03d}.mp4"
                done = subprocess.run(tips.shot_command(src, at, 1.5, "center", "", out, True), capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr[-300:])
                self.assertIn("Audio:", _streams(out))
                pieces.append(f"file '{out}'")
            (d / "shots.txt").write_text("\n".join(pieces) + "\n")
            voice = d / "voice.wav"
            subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=2.5",
                            str(voice)], check=True, capture_output=True)
            final = d / "tip.mp4"                              # the same mix the tip Short is built with
            done = subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(d / "shots.txt"),
                                   "-i", str(voice), "-filter_complex", "[0:v]format=yuv420p[v];" + tips.mix(tips.LEAD),
                                   "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(final)],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr[-300:])
            self.assertTrue(final.exists())


if __name__ == "__main__":
    unittest.main()
