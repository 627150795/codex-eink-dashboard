import tempfile
import unittest
from pathlib import Path

from PIL import Image

from codex_eink.service import FrameCache, frame_digest, quantize_sync_time, should_upload


class ServiceTests(unittest.TestCase):
    def test_identical_frame_is_suppressed(self):
        image = Image.new("1", (212, 104), 1)
        digest = frame_digest(image)
        self.assertFalse(should_upload(digest, digest))
        self.assertTrue(should_upload(digest, None))

    def test_sync_time_changes_only_every_five_minutes(self):
        self.assertEqual(quantize_sync_time(601), 600)
        self.assertEqual(quantize_sync_time(899), 600)
        self.assertEqual(quantize_sync_time(900), 900)

    def test_frame_cache_persists_target(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = FrameCache(Path(folder) / ".state.json")
            target = {"device_address": "test-device", "image_index": 0, "name_prefix": "SKD-CLOCK"}
            cache.save(digest="abc", synced_at=1.0, resolution=(212, 104), target=target)
            loaded = cache.load()
        self.assertEqual(loaded["frame_digest"], "abc")
        self.assertEqual(loaded["resolution"], [212, 104])
        self.assertEqual(loaded["target"], target)


if __name__ == "__main__":
    unittest.main()
