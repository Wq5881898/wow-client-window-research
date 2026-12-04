import tempfile
import unittest
from pathlib import Path
from PIL import Image

from scripts.client_image_view import build_view_copy


class TestClientImageView(unittest.TestCase):
    def test_downscales_oversized_png_without_modifying_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "raw_full.png"
            out = Path(tmp) / "view_copy.jpg"
            # Generate noisy 2560x1440 PNG > 512 KiB
            import os
            raw = os.urandom(2560 * 1440 * 3)
            img = Image.frombytes("RGB", (2560, 1440), raw)
            img.save(src, format="PNG")
            orig_bytes = src.read_bytes()
            self.assertGreater(len(orig_bytes), 524288)

            res = build_view_copy(src, out, max_edge=1600, max_bytes=524288)
            self.assertEqual(src.read_bytes(), orig_bytes)
            self.assertLessEqual(max(res["out_w"], res["out_h"]), 1600)
            self.assertLessEqual(res["out_bytes"], 524288)
            self.assertTrue(Path(res["output"]).exists())

    def test_crop_emits_lossless_png_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "screen.png"
            Image.new("RGB", (1920, 1080), color=(20, 40, 60)).save(src, format="PNG")

            with self.assertRaises(ValueError):
                build_view_copy(src, src)

            out = Path(tmp) / "chat_crop.png"
            res = build_view_copy(src, out, crop=(10, 700, 500, 300))
            self.assertEqual((res["out_w"], res["out_h"]), (500, 300))
            self.assertEqual(res["media_type"], "image/png")
            self.assertLessEqual(res["out_bytes"], 524288)


if __name__ == "__main__":
    unittest.main()
