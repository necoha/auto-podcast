import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET

import cleanup_orphan_mp3 as cleanup


TODAY = cleanup.date(2026, 12, 18)
SCRIPT = Path(cleanup.__file__).resolve()


class OrphanCleanupTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "episodes").mkdir()
        (self.root / "episodes_deep").mkdir()
        self.feed("feed.xml", "episodes/episode_2_20260703.mp3?download=1")
        self.feed("feed_deep.xml", "episodes_deep/deep_3_20260704.mp3")

    def feed(self, name, *urls):
        rss = ET.Element("rss")
        channel = ET.SubElement(rss, "channel")
        for url in urls:
            item = ET.SubElement(channel, "item")
            ET.SubElement(item, "enclosure", url=f"https://example.test/podcast/{url}")
        ET.ElementTree(rss).write(self.root / name)

    def audio(self, relative_path):
        path = self.root / relative_path
        path.write_bytes(b"sample")
        return path

    def test_date_in_name_and_references_from_both_feeds(self):
        orphan = self.audio("episodes/episode_4_20260703.mp3")
        deep_orphan = self.audio("episodes_deep/deep_5_20260704.mp3")
        self.audio("episodes/episode_2_20260703.mp3")
        self.audio("episodes_deep/deep_3_20260704.mp3")
        # A cross-directory reference still protects a matching basename.
        self.audio("episodes/episode_6_20260703.mp3")
        self.feed("feed_deep.xml", "episodes_deep/deep_3_20260704.mp3",
                  "episodes_deep/episode_6_20260703.mp3")
        recent = self.audio("episodes/episode_7_20261217.mp3")
        os.utime(recent, (1, 1))
        self.audio("episodes/episode_8_20261019.mp3")  # Exactly 60 days old.
        expired = self.audio("episodes/episode_9_20261018.mp3")
        self.audio("episodes/episode_10_20260230.mp3")
        self.audio("episodes/episode_10_20260703.wav")
        self.audio("episodes/episode_1_20260217.mp3")
        (self.root / "episodes/episode_11_20260703.mp3").symlink_to(recent)
        self.assertCountEqual(
            cleanup.find_candidates(self.root, TODAY, 60),
            [orphan, deep_orphan, expired],
        )

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.root), *args],
            check=True, text=True, capture_output=True,
        ).stdout

    def test_dry_run_and_apply_keep_rss_and_referenced_audio_unchanged(self):
        old = self.audio("episodes/episode_4_20260703.mp3")
        retained = self.audio("episodes_deep/deep_3_20260704.mp3")
        before = [(self.root / name).read_bytes() for name in cleanup.FEEDS]
        self.assertIn("Would remove episodes/episode_4_20260703.mp3", self.run_cli())
        self.assertTrue(old.exists())
        self.assertIn("Removed episodes/episode_4_20260703.mp3", self.run_cli("--apply"))
        self.assertFalse(old.exists())
        self.assertTrue(retained.exists())
        self.assertEqual(before, [(self.root / name).read_bytes() for name in cleanup.FEEDS])

    def test_apply_skips_when_either_feed_is_unusable(self):
        old = self.audio("episodes/episode_4_20260703.mp3")
        feed = self.root / "feed_deep.xml"
        feed.unlink()
        self.assertIn("Skipping orphan MP3 cleanup", self.run_cli("--apply"))
        for contents in ("<rss>", "<rss><channel/></rss>", "<rss><channel><item/></channel></rss>"):
            with self.subTest(contents=contents):
                feed.write_text(contents)
                self.assertIn("Skipping orphan MP3 cleanup", self.run_cli("--apply"))
        self.assertTrue(old.exists())


if __name__ == "__main__":
    unittest.main()
