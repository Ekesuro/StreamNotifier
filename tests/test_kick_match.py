"""App-level tests for the Kick import: matching names against (a fake) Kick API.
The Windows-only modules are stubbed so this runs anywhere."""

import base64
import ctypes
import io
import os
import sys
import threading
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _m in ("pystray", "websocket", "webview", "winreg", "winotify"):
    sys.modules.setdefault(_m, mock.MagicMock())
if not hasattr(ctypes, "WinDLL"):
    ctypes.WinDLL = mock.MagicMock()
if not hasattr(ctypes, "windll"):
    ctypes.windll = mock.MagicMock()

import stream_notifier as sn  # noqa: E402

KICK = {"lada2much": 1, "barbee_02": 2, "snugglyvr": 3, "godwincz": 4}


class FakeKick(sn.KickApi):
    """KickApi with the HTTP layer replaced: /channels and /users answer from KICK."""

    def __init__(self, reject=()):
        super().__init__()
        self.requests = []
        self.reject = set(reject)

    def get(self, creds, url):
        self.requests.append(url)
        q = sn.urllib.parse.parse_qs(sn.urllib.parse.urlparse(url).query)
        if "/channels" in url:
            slugs = q.get("slug", [])
            if self.reject & set(slugs):
                raise urllib.error.HTTPError(url, 400, "bad slug", {}, None)
            return {"data": [{"slug": s, "broadcaster_user_id": KICK[s]} for s in slugs if s in KICK]}
        ids = {int(i) for i in q.get("id", [])}
        return {"data": [{"user_id": uid, "name": slug.capitalize(), "profile_picture": f"https://img/{uid}"}
                         for slug, uid in KICK.items() if uid in ids]}


def make_app(keys=True, streamers=()):
    app = object.__new__(sn.App)
    app.cfg = {"kick": {"client_id": "id" if keys else "", "client_secret": "s" if keys else ""},
               "streamers": [{"platform": p, "name": n, "notify": True} for p, n in streamers]}
    app.lock = threading.RLock()
    app.kick = FakeKick()
    return app


class KickMatch(unittest.TestCase):
    def test_found_missing_and_already_added(self):
        app = make_app(streamers=[("kick", "lada2much")])
        r = app.kick_match(["Lada2Much", "BarBee_02", "NoSuchOne"], fix_ocr=False)
        self.assertTrue(r["ok"])
        got = {c["login"]: c for c in r["channels"]}
        self.assertEqual(set(got), {"lada2much", "barbee_02"})
        self.assertTrue(got["lada2much"]["added"])
        self.assertFalse(got["barbee_02"]["added"])
        self.assertEqual(got["barbee_02"]["avatar"], "https://img/2")
        self.assertEqual(r["unmatched"], ["NoSuchOne"])

    def test_misread_letter_is_corrected_but_flagged(self):
        app = make_app()
        r = app.kick_match(["SnuggIyVR"], fix_ocr=True)  # I instead of l
        self.assertEqual([c["login"] for c in r["channels"]], ["snugglyvr"])
        self.assertTrue(r["channels"][0]["corrected"])
        self.assertEqual(r["channels"][0]["read_as"], "SnuggIyVR")

    def test_typed_names_are_not_corrected(self):
        r = make_app().kick_match(["SnuggIyVR"], fix_ocr=False)
        self.assertEqual(r["channels"], [])
        self.assertEqual(r["unmatched"], ["SnuggIyVR"])

    def test_duplicates_collapse(self):
        r = make_app().kick_match(["GodwinCZ", "GodwinCz"], fix_ocr=False)
        self.assertEqual(len(r["channels"]), 1)

    def test_one_rejected_slug_does_not_lose_the_rest(self):
        app = make_app()
        app.kick = FakeKick(reject={"barbee-02"})
        r = app.kick_match(["BarBee_02", "Lada2Much"], fix_ocr=False)
        self.assertEqual({c["login"] for c in r["channels"]}, {"barbee_02", "lada2much"})

    def test_needs_keys(self):
        self.assertEqual(make_app(keys=False).kick_match(["x"], False), {"ok": False, "need_keys": True})

    def test_typed_text(self):
        r = make_app().kick_check_names("kick.com/lada2much\nbarbee_02")
        self.assertEqual(len(r["channels"]), 2)
        self.assertFalse(make_app().kick_check_names("  ")["ok"])


class ReadScreenshot(unittest.TestCase):
    def png(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (40, 40)).save(buf, "PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    def test_screenshot_flow_with_fake_ocr(self):
        lines = [{"text": "Following", "x": 10, "y": 10, "w": 80, "h": 18},
                 {"text": "Lada2Much", "x": 50, "y": 50, "w": 80, "h": 13},
                 {"text": "BarBee_02", "x": 50, "y": 100, "w": 75, "h": 14}]
        with mock.patch.object(sn.kick_import, "ocr_lines", return_value=lines), mock.patch.object(sn, "log"):
            r = make_app().kick_read_screenshot(self.png())
        self.assertTrue(r["ok"])
        self.assertEqual(r["read"], 2)
        self.assertEqual({c["login"] for c in r["channels"]}, {"lada2much", "barbee_02"})

    def test_not_an_image(self):
        r = make_app().kick_read_screenshot("data:image/png;base64,bm90IGFuIGltYWdl")
        self.assertFalse(r["ok"])

    def test_ocr_unavailable(self):
        err = sn.kick_import.OcrUnavailable("no OCR language")
        with mock.patch.object(sn.kick_import, "ocr_lines", side_effect=err), mock.patch.object(sn, "log"):
            r = make_app().kick_read_screenshot(self.png())
        self.assertEqual((r["ok"], r.get("no_ocr")), (False, True))

    def test_real_ocr_import_fails_cleanly_off_windows(self):
        if sys.platform == "win32":
            self.skipTest("Windows has the real engine")
        from PIL import Image
        with self.assertRaises(sn.kick_import.OcrUnavailable):
            sn.kick_import.ocr_lines(Image.new("RGB", (10, 10)))


if __name__ == "__main__":
    unittest.main()
