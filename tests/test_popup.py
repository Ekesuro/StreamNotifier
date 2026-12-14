"""Tests for the in-game pop-up logic. Showing the window over a game needs a Windows PC."""

import ctypes
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _m in ("pystray", "websocket", "webview", "winreg", "winotify"):
    sys.modules.setdefault(_m, mock.MagicMock())
if not hasattr(ctypes, "WinDLL"):
    ctypes.WinDLL = mock.MagicMock()
if not hasattr(ctypes, "windll"):
    ctypes.windll = mock.MagicMock()

import stream_notifier as sn  # noqa: E402
import win_notify as wn  # noqa: E402


class Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class Decide(unittest.TestCase):
    def test_auto_only_when_windows_hides_banners(self):
        self.assertTrue(sn.popup_wanted("auto", wn.QUNS_BUSY))
        self.assertTrue(sn.popup_wanted("auto", wn.QUNS_PRESENTATION))
        self.assertFalse(sn.popup_wanted("auto", 5))     # accepts notifications: the toast shows itself
        self.assertFalse(sn.popup_wanted("auto", None))  # unknown

    def test_always_and_off(self):
        self.assertTrue(sn.popup_wanted("always", 5))
        self.assertFalse(sn.popup_wanted("off", wn.QUNS_BUSY))

    def test_never_over_exclusive_full_screen(self):
        for mode in sn.POPUP_MODES:
            self.assertFalse(sn.popup_wanted(mode, wn.QUNS_D3D_FULL_SCREEN))

    def test_default_mode_is_auto(self):
        with mock.patch.object(sn, "CONFIG_PATH", "/nonexistent/config.json"):
            self.assertEqual(sn.load_config()["popup"], "auto")


class Placement(unittest.TestCase):
    def test_top_right_of_game_monitor(self):
        # second monitor right of a 1920 px one
        x, y, w, h = sn.popup_rect(Rect(1920, 0, 4480, 1440), 1.0, 1)
        self.assertEqual((w, h), (sn.POPUP_CSS_W, sn.POPUP_CARD_H))
        self.assertEqual(x + w, 4480 - sn.POPUP_MARGIN)
        self.assertEqual(y, sn.POPUP_MARGIN)

    def test_scaled_and_stacked(self):
        x, y, w, h = sn.popup_rect(Rect(0, 0, 3840, 2160), 1.5, 3)
        self.assertEqual(w, int(sn.POPUP_CSS_W * 1.5))
        self.assertEqual(h, int((3 * sn.POPUP_CARD_H + 2 * sn.POPUP_GAP) * 1.5))
        self.assertEqual(x, 3840 - w - int(sn.POPUP_MARGIN * 1.5))


def make_app():
    app = sn.App.__new__(sn.App)
    app.cfg = {}
    app.popup_alerts, app.popup_visible, app.popup_shown_once = [], False, False
    app.popup_lock = threading.Lock()
    app.quitting = False
    return app


def card(i):
    return {"id": f"twitch-s{i}", "name": f"S{i}", "url": f"https://twitch.tv/s{i}"}


class Stack(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.render = mock.patch.object(self.app, "render_popup").start()
        mock.patch.object(sn.threading, "Thread").start()
        self.addCleanup(mock.patch.stopall)

    def test_caps_and_replaces(self):
        for i in range(5):
            self.app.show_popup(card(i))
        self.app.show_popup(card(3))  # same channel again moves to the end, no duplicate
        self.assertEqual([a["id"] for a in self.app.popup_alerts], ["twitch-s2", "twitch-s4", "twitch-s3"])
        self.assertTrue(all(a["until"] > a["at"] for a in self.app.popup_alerts))

    def test_open_launches_stream_and_closes_card(self):
        self.app.show_popup(card(1))
        with mock.patch.object(sn.webbrowser, "open") as op:
            self.app.popup_open("twitch-s1")
        op.assert_called_once_with("https://twitch.tv/s1")
        self.assertEqual(self.app.popup_alerts, [])

    def test_maybe_popup_follows_mode_and_state(self):
        with mock.patch.object(sn.win_notify, "notification_state_code", return_value=wn.QUNS_BUSY), \
                mock.patch.object(sn, "log"), mock.patch.object(self.app, "show_popup") as show:
            self.app.maybe_popup(card(1))                # saved mode: auto
            self.app.cfg["popup"] = "off"
            self.app.maybe_popup(card(2))
            self.app.maybe_popup(card(3), mode="always")  # Settings test with an unsaved choice
        self.assertEqual([c.args[0]["id"] for c in show.call_args_list], ["twitch-s1", "twitch-s3"])


class Notify(unittest.TestCase):
    def test_live_alert_goes_to_toast_and_popup(self):
        app = make_app()
        started = []
        with mock.patch.object(app, "toast"), \
                mock.patch.object(sn.threading, "Thread", side_effect=lambda target, args, daemon: started.append(args)
                                  or mock.MagicMock()):
            app.notify(("kick", "ann"), {"display": "Ann", "title": "Hi", "game": "Chess", "avatar": "a.png"})
        c = started[0][0]
        self.assertEqual((c["id"], c["name"], c["platform"], c["title"], c["game"], c["avatar"]),
                         ("kick-ann", "Ann", "Kick", "Hi", "Chess", "a.png"))
        self.assertEqual(c["url"], "https://kick.com/ann")


if __name__ == "__main__":
    unittest.main()
