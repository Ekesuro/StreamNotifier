"""Tests for reading Kick follows from screenshots. Run: python -m unittest discover tests"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kick_import as k  # noqa: E402

FIXTURES = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "kick_ocr_lines.json"), encoding="utf-8"))
FOLLOWED = ["godwincz", "nezbedaaa", "lada2much", "barbee_02", "snugglyvr", "wesperfey"]


def names(fixture):
    return [n.lower() for n in k.extract_names(FIXTURES[fixture])]


class ExtractNames(unittest.TestCase):
    def test_sidebar_collapsed(self):
        # five shown before "Show More"
        self.assertEqual(names("kick_sidebar_collapsed"), FOLLOWED[:5])

    def test_sidebar_expanded_stops_at_recommended(self):
        got = names("kick_sidebar_expanded")
        self.assertEqual(got, FOLLOWED)
        self.assertNotIn("sjilly_kkt", got)

    def test_following_page(self):
        got = names("kick_following_page")
        self.assertEqual(sorted(got), sorted(FOLLOWED))
        for wrong in ("sjilly_kkt", "slim", "czech", "dispatch", "browse", "events", "drops", "l2m", "showless"):
            self.assertNotIn(wrong, got)

    def test_without_following_heading(self):
        lines = [l for l in FIXTURES["kick_sidebar_collapsed"] if l["text"] != "Following"]
        self.assertEqual(names_from(lines), FOLLOWED[:5])

    def test_category_under_name_is_skipped(self):
        lines = [{"text": "SomeStreamer", "x": 50, "y": 50, "w": 90, "h": 14},
                 {"text": "Fortnite", "x": 50, "y": 70, "w": 60, "h": 14},
                 {"text": "OtherOne", "x": 50, "y": 102, "w": 70, "h": 14}]
        self.assertEqual(names_from(lines), ["somestreamer", "otherone"])

    def test_empty(self):
        self.assertEqual(k.extract_names([]), [])


def names_from(lines):
    return [n.lower() for n in k.extract_names(lines)]


class SplitLines(unittest.TestCase):
    def test_far_apart_words_are_split(self):
        # Windows OCR may return "GodwinCZ 106" as one line although the count is far to the right
        line = [("GodwinCZ", 55, 53, 71, 13), ("106", 209, 54, 27, 15)]
        segs = k.split_lines([line])
        self.assertEqual([s["text"] for s in segs], ["GodwinCZ", "106"])

    def test_words_of_a_phrase_stay_together(self):
        line = [("Just", 54, 72, 30, 17), ("Chatting", 89, 72, 53, 17)]
        self.assertEqual([s["text"] for s in k.split_lines([line])], ["Just Chatting"])


class Variants(unittest.TestCase):
    def test_slug_variants(self):
        self.assertEqual(k.slug_variants("BarBee_02"), ["barbee_02", "barbee-02"])
        self.assertEqual(k.slug_variants("xQc"), ["xqc"])

    def test_ocr_fix_variants(self):
        v = k.ocr_fix_variants("SnuggIyVR")  # capital I misread for l
        self.assertIn("snugglyvr", v)
        self.assertLessEqual(len(k.ocr_fix_variants("lllllllllllllll")), 8)

    def test_typed_names(self):
        text = "https://kick.com/xqc\n@Lada2Much, BarBee_02\n\nkick.com/popout/Someone/chat\nxqc"
        self.assertEqual(k.parse_typed_names(text), ["xqc", "Lada2Much", "BarBee_02", "Someone"])


class PrepareImage(unittest.TestCase):
    def test_dark_screenshot_is_inverted_and_upscaled(self):
        from PIL import Image
        img = Image.new("RGB", (300, 360), (14, 14, 16))
        g, scale = k.prepare_image(img)
        self.assertEqual(g.mode, "L")
        self.assertGreater(scale, 1)
        self.assertEqual(g.size, (300 * scale, 360 * scale))
        self.assertGreater(g.getpixel((0, 0)), 200)  # dark background became light

    def test_huge_image_is_shrunk(self):
        from PIL import Image
        g, scale = k.prepare_image(Image.new("L", (12000, 500), 255), max_dim=10000)
        self.assertEqual(max(g.size), 10000)
        self.assertLess(scale, 1)


if __name__ == "__main__":
    unittest.main()
