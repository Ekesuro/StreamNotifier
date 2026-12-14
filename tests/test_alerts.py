"""Tests for toasts and the app identity (priority list). Windows-only modules are stubbed, so this runs
anywhere; real toast delivery and shortcuts still need a Windows PC."""

import ctypes
import os
import sys
import unittest
import xml.etree.ElementTree as ET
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


class ToastXml(unittest.TestCase):
    def test_live_alert(self):
        x = ET.fromstring(wn.toast_xml("Ann is live on Twitch", ["Title", "Game"], launch="https://twitch.tv/ann",
                                       actions=[("Watch", "https://twitch.tv/ann")], icon="C:\\data\\icon.png"))
        self.assertEqual(x.get("scenario"), "urgent")
        self.assertEqual(x.get("launch"), "https://twitch.tv/ann")
        self.assertEqual(x.get("activationType"), "protocol")
        self.assertEqual([t.text for t in x.iter("text")], ["Ann is live on Twitch", "Title", "Game"])
        act = x.find("actions/action")
        self.assertEqual((act.get("content"), act.get("arguments"), act.get("activationType")),
                         ("Watch", "https://twitch.tv/ann", "protocol"))
        self.assertTrue(x.find(".//image").get("src").startswith("file:///"))
        self.assertEqual(x.find("audio").get("src"), "ms-winsoundevent:Notification.Default")

    def test_escaping(self):
        title = 'Tom & "Jerry" <live>'
        url = "https://kick.com/a?b=1&c=2"
        x = ET.fromstring(wn.toast_xml(title, ["a < b & c"], launch=url, actions=[("Watch", url)]))
        self.assertEqual(x.find(".//text").text, title)
        self.assertEqual(x.get("launch"), url)
        self.assertEqual(x.find("actions/action").get("arguments"), url)

    def test_plain_toast(self):
        x = ET.fromstring(wn.toast_xml("Test", urgent=False, sound=False))
        self.assertIsNone(x.get("scenario"))
        self.assertIsNone(x.get("launch"))
        self.assertIsNone(x.find("actions"))
        self.assertEqual(x.find("audio").get("silent"), "true")

    def test_empty_lines_skipped(self):
        x = ET.fromstring(wn.toast_xml("T", ["", None, "x"]))
        self.assertEqual([t.text for t in x.iter("text")], ["T", "x"])


class Shortcuts(unittest.TestCase):
    def test_needs_update(self):
        ok = {"target": "C:\\Apps\\StreamNotifier.exe", "args": "--hidden", "app_id": wn.APP_ID}
        self.assertFalse(wn.shortcut_needs_update(ok, "C:\\Apps\\StreamNotifier.exe", "--hidden"))
        self.assertTrue(wn.shortcut_needs_update(None, "x", ""))
        self.assertTrue(wn.shortcut_needs_update({**ok, "app_id": ""}, ok["target"], "--hidden"))  # pre-1.2 shortcut
        self.assertTrue(wn.shortcut_needs_update(ok, "D:\\Moved\\StreamNotifier.exe", "--hidden"))
        self.assertTrue(wn.shortcut_needs_update(ok, ok["target"], ""))

    def test_sync_writes_start_menu_and_startup_with_same_app_id(self):
        with mock.patch.object(sn, "startup_enabled", return_value=True), \
                mock.patch.object(sn.win_notify, "read_shortcut", return_value=None), \
                mock.patch.object(sn.win_notify, "write_shortcut") as write:
            sn.sync_shortcuts()
        paths = {c.args[0]: c for c in write.call_args_list}
        self.assertEqual(set(paths), {sn.START_MENU_LNK, sn.STARTUP_LNK})
        self.assertIn("--hidden", paths[sn.STARTUP_LNK].args[2])
        self.assertNotIn("--hidden", paths[sn.START_MENU_LNK].args[2])
        for c in write.call_args_list:  # both use the default app_id = APP_ID
            self.assertNotIn("app_id", c.kwargs)

    def test_sync_skips_disabled_startup_and_current_shortcuts(self):
        def current(path):
            target, args = sn.launch_command(hidden=False)
            return {"target": target, "args": args, "app_id": wn.APP_ID}
        with mock.patch.object(sn, "startup_enabled", return_value=False), \
                mock.patch.object(sn.win_notify, "read_shortcut", side_effect=current), \
                mock.patch.object(sn.win_notify, "write_shortcut") as write:
            sn.sync_shortcuts()
        write.assert_not_called()

    def test_set_startup_uses_app_id_shortcut(self):
        with mock.patch.object(sn.win_notify, "write_shortcut") as write:
            sn.set_startup(True)
        self.assertEqual(write.call_args.args[0], sn.STARTUP_LNK)


class Diagnostics(unittest.TestCase):
    def test_identity_report_flags_mismatch(self):
        with mock.patch.object(wn, "process_app_id", return_value=wn.APP_ID), \
                mock.patch.object(wn, "registered_name", return_value="Stream Notifier"):
            r = wn.identity_report({"start menu": {"app_id": wn.APP_ID}, "startup": {"app_id": ""}})
        self.assertIn(f"process {wn.APP_ID}", r)
        self.assertIn("registry ok", r)
        self.assertIn(f"start menu shortcut {wn.APP_ID}", r)
        self.assertNotIn(f"{wn.APP_ID} MISMATCH", r)
        self.assertIn("startup shortcut (no ID) MISMATCH", r)

    def test_dismissal_text(self):
        self.assertIn("SUPPRESSED", wn.describe_dismissal(2, 0.2))
        self.assertIn("banner shown", wn.describe_dismissal(2, 6.1))
        self.assertIn("by the user", wn.describe_dismissal(0, 3))
        self.assertIn("reason 9", wn.describe_dismissal(9, 1))

    def test_identity_report_missing(self):
        with mock.patch.object(wn, "process_app_id", return_value=""), \
                mock.patch.object(wn, "registered_name", return_value=""):
            r = wn.identity_report({"start menu": None})
        self.assertIn("process (none)", r)
        self.assertIn("registry MISSING", r)
        self.assertIn("start menu shortcut missing", r)

    def test_toast_logs_app_id_and_state(self):
        app = sn.App.__new__(sn.App)
        app.cfg = {}
        with mock.patch.object(sn.win_notify, "show_toast"), \
                mock.patch.object(sn.win_notify, "notification_state", return_value="busy"), \
                mock.patch.object(sn.win_notify, "notifications_blocked", return_value=None), \
                mock.patch.object(sn.threading, "Thread"), mock.patch.object(sn, "log") as log:
            app.toast("T", ["a"], tag="test", background=False)
        text = " | ".join(c.args[0] for c in log.call_args_list)
        self.assertIn(f"app ID {wn.APP_ID}", text)
        self.assertIn("style standard", text)
        self.assertIn("state: busy", text)
        self.assertIn("shown as standard toast", text)


class AppToasts(unittest.TestCase):
    def make_app(self):
        app = sn.App.__new__(sn.App)
        app.cfg = {}
        return app

    def test_urgent_first_then_normal_then_winotify(self):
        app = self.make_app()
        sent = []

        def fail(xml, tag, on_failed=None, **_):
            sent.append(ET.fromstring(xml).get("scenario"))
            raise OSError("nope")
        with mock.patch.object(sn.win_notify, "show_toast", side_effect=fail), \
                mock.patch.object(sn, "log"):
            winotify = sys.modules["winotify"]
            winotify.Notification.reset_mock()
            app.toast("T", ["a"], launch="https://x", actions=[("Watch", "https://x")], background=False,
                      style="important")
        self.assertEqual(sent, ["urgent", None])
        winotify.Notification.assert_called_once()
        self.assertEqual(winotify.Notification.call_args.kwargs["app_id"], wn.APP_ID)

    def test_dropped_urgent_toast_is_resent_plain(self):
        app = self.make_app()
        calls = []

        def show(xml, tag, on_failed=None, **_):
            calls.append((ET.fromstring(xml).get("scenario"), tag))
            if on_failed:
                on_failed(-2143420143)  # Windows reports the urgent toast failed
        with mock.patch.object(sn.win_notify, "show_toast", side_effect=show), mock.patch.object(sn, "log"):
            app.toast("T", ["a"], tag="twitch-ann", background=False, style="important")
        self.assertEqual(calls, [("urgent", "twitch-ann"), (None, "twitch-ann")])

    def test_alert_style_setting(self):
        app = self.make_app()
        for saved, expected in ((None, [None]), ("standard", [None]), ("important", ["urgent"]), ("bogus", [None])):
            app.cfg = {} if saved is None else {"alert_style": saved}
            calls = []
            with mock.patch.object(sn.win_notify, "show_toast",
                                   side_effect=lambda xml, tag, on_failed=None, **_: calls.append(
                                       ET.fromstring(xml).get("scenario"))):
                app.toast("T", ["a"], background=False)
            self.assertEqual(calls, expected, saved)

    def test_default_style_is_standard(self):
        with mock.patch.object(sn, "CONFIG_PATH", "/nonexistent/config.json"):
            self.assertEqual(sn.load_config()["alert_style"], "standard")

    def test_notify_builds_live_alert(self):
        app = self.make_app()
        with mock.patch.object(app, "toast") as toast:
            app.notify(("twitch", "ann"), {"display": "Ann", "title": " Hello ", "game": "Chess"})
        args, kw = toast.call_args
        self.assertEqual(args[0], "Ann is live on Twitch")
        self.assertEqual(args[1], ["Hello", "Chess"])
        self.assertEqual(kw["tag"], "twitch-ann")
        self.assertEqual(kw["actions"], [("Watch", kw["launch"])])


if __name__ == "__main__":
    unittest.main()
