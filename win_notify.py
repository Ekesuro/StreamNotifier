"""Windows toasts under Stream Notifier's own app identity.

Windows only lists an app on its priority notifications list (the apps whose alerts still show during
Do Not Disturb, e.g. while gaming) when it is a real app: a registered AppUserModelID and a Start menu
shortcut carrying that ID. This module sets that up and sends toasts through WinRT directly, marked
"urgent" so Windows 11 treats them as important notifications.

Everything that touches Windows is imported lazily, so toast_xml() and the tests run anywhere.
"""

import collections
import ctypes
import os
import time
from xml.sax.saxutils import escape, quoteattr

APP_ID = "Ekesuro.StreamNotifier"  # AppUserModelID, shared by the process, both shortcuts and the toasts
_AUMID_KEY = "Software\\Classes\\AppUserModelId\\" + APP_ID


def toast_xml(title, lines=(), *, launch=None, actions=(), icon=None, urgent=True, sound=True):
    """Toast content XML. launch/action targets are URLs opened when clicked (protocol activation)."""
    attrs = ""
    if launch:
        attrs += f" launch={quoteattr(launch)} activationType=\"protocol\""
    if urgent:
        attrs += ' scenario="urgent"'
    texts = "".join(f"<text>{escape(t)}</text>" for t in [title, *lines] if t)
    image = ""
    if icon:
        src = "file:///" + os.path.abspath(icon).replace("\\", "/")
        image = f"<image placement=\"appLogoOverride\" src={quoteattr(src)}/>"
    audio = ('<audio src="ms-winsoundevent:Notification.Default"/>' if sound else '<audio silent="true"/>')
    acts = "".join(f"<action content={quoteattr(label)} activationType=\"protocol\" arguments={quoteattr(url)}/>"
                   for label, url in actions)
    acts = f"<actions>{acts}</actions>" if acts else ""
    return (f"<toast{attrs}><visual><binding template=\"ToastGeneric\">{texts}{image}</binding></visual>"
            f"{audio}{acts}</toast>")


_recent = collections.deque(maxlen=20)  # keep recent toasts (and their failed handlers) alive


def show_toast(xml, tag=None, on_failed=None, on_event=None):
    """Show a toast via WinRT. Raises if Windows refuses it outright; on_failed(error_code) is called if
    Windows drops it later (the caller can then retry with a plainer toast). on_event(text) gets
    "failed ..." / "dismissed ..." for the diagnostic log."""
    from winrt.windows.data.xml.dom import XmlDocument
    from winrt.windows.ui.notifications import ToastNotification, ToastNotificationManager

    doc = XmlDocument()
    doc.load_xml(xml)
    toast = ToastNotification(doc)
    if tag:
        toast.tag = tag[:64]  # a newer alert for the same channel replaces the old one in the notification center
    def failed(_sender, args):
        code = getattr(args, "error_code", None)
        if on_event:
            on_event(f"failed (error {code})")
        if on_failed:
            on_failed(code)
    toast.add_failed(failed)
    if on_event:
        sent = time.monotonic()
        toast.add_dismissed(lambda _s, args: on_event(
            describe_dismissal(getattr(args, "reason", None), time.monotonic() - sent)))
    _recent.append(toast)
    ToastNotificationManager.create_toast_notifier_with_id(APP_ID).show(toast)


SUPPRESSED_WITHIN = 1.5  # s: a "timed out" this soon means Windows never showed the banner


def describe_dismissal(reason, after):
    """Log text for a toast's Dismissed event. reason: 0 user, 1 app, 2 timed out; after: seconds since sent."""
    try:
        reason = int(reason)
    except (TypeError, ValueError):
        return f"dismissed (reason {reason}) after {after:.1f} s"
    if reason == 2:
        if after < SUPPRESSED_WITHIN:
            return f"banner SUPPRESSED by Windows (timed out after {after:.1f} s, moved to notification centre)"
        return f"banner shown, timed out after {after:.1f} s"
    return {0: f"dismissed by the user after {after:.1f} s", 1: f"hidden by the app after {after:.1f} s"}.get(
        reason, f"dismissed (reason {reason}) after {after:.1f} s")


def in_notification_center(tag):
    """True/False whether a toast with this tag is in the notification centre, None if it can't be read."""
    try:
        from winrt.windows.ui.notifications import ToastNotificationManager
        return any(t.tag == tag[:64] for t in ToastNotificationManager.history.get_history_with_id(APP_ID))
    except Exception:
        return None


_QUNS = {1: "no user signed in", 2: "busy (a full-screen app is in front)", 3: "Direct3D exclusive full screen",
         4: "presentation mode", 5: "accepts notifications", 6: "quiet time (first hour after an update)",
         7: "a Store app is in front"}


QUNS_BUSY, QUNS_D3D_FULL_SCREEN, QUNS_PRESENTATION = 2, 3, 4


def notification_state_code():
    """SHQueryUserNotificationState value (see _QUNS), or None if it can't be read."""
    try:
        v = ctypes.c_int()
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(v)) == 0:
            return v.value
    except Exception:
        pass
    return None


def notification_state(code=None):
    """What Windows reports about showing notifications right now, in words."""
    code = notification_state_code() if code is None else code
    return "unknown" if code is None else _QUNS.get(code, f"state {code}")


def process_app_id():
    """The AppUserModelID Windows has for this process ("" if none was set)."""
    try:
        p = ctypes.c_wchar_p()
        if ctypes.windll.shell32.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(p)) != 0:
            return ""
        value = p.value or ""
        ctypes.windll.ole32.CoTaskMemFree(p)
        return value
    except Exception:
        return ""


def registered_name():
    """DisplayName registered for APP_ID under HKCU\\Software\\Classes\\AppUserModelId, or ""."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUMID_KEY) as k:
            return winreg.QueryValueEx(k, "DisplayName")[0]
    except OSError:
        return ""


def identity_report(shortcuts):
    """One log line comparing the IDs the toasts use with the process and the shortcuts.
    shortcuts: {label: read_shortcut(path) result or None}."""
    parts = [f"toasts use {APP_ID}", f"process {process_app_id() or '(none)'}",
             f"registry {'ok' if registered_name() else 'MISSING'}"]
    for label, sc in shortcuts.items():
        if sc is None:
            parts.append(f"{label} shortcut missing")
        else:
            sid = sc.get("app_id") or "(no ID)"
            parts.append(f"{label} shortcut {sid}{'' if sid == APP_ID else ' MISMATCH'}")
    return ", ".join(parts)


def notifications_blocked():
    """A short reason when Windows has notifications turned off for this app (or for all apps), else None."""
    try:
        from winrt.windows.ui.notifications import NotificationSetting, ToastNotificationManager
        setting = ToastNotificationManager.create_toast_notifier_with_id(APP_ID).setting
    except Exception:
        return None
    return {
        NotificationSetting.DISABLED_FOR_APPLICATION: "Notifications for Stream Notifier are turned off in Windows.",
        NotificationSetting.DISABLED_FOR_USER: "Notifications are turned off for all apps in Windows.",
        NotificationSetting.DISABLED_BY_GROUP_POLICY: "Notifications are turned off by a group policy.",
    }.get(setting)


# ---------------------------------------------------------------- app identity

def set_process_app_id():
    """Call before any window exists: windows, taskbar button and toasts then belong to APP_ID."""
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(APP_ID))


def register_app_id(display_name, icon_png):
    """Name and icon Windows shows for toasts from APP_ID (also before the Start menu shortcut exists)."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _AUMID_KEY) as k:
        winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, display_name)
        winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, icon_png)


# Shell link COM (IShellLinkW / IPersistFile / IPropertyStore) through ctypes, so no pywin32 is needed.
# Vtable indexes count the IUnknown methods (0-2).
_SL_SET_DESCRIPTION, _SL_SET_WORKDIR, _SL_GET_ARGS, _SL_SET_ARGS = 7, 9, 10, 11
_SL_GET_PATH, _SL_SET_ICON, _SL_SET_PATH = 3, 17, 20
_PF_LOAD, _PF_SAVE = 5, 6
_PS_GET_VALUE, _PS_SET_VALUE, _PS_COMMIT = 5, 6, 7
_VT_LPWSTR = 31


class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]


class _PROPVARIANT(ctypes.Structure):  # 24 bytes on x64, 16 on x86, like the real one
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("ptr", ctypes.c_void_p), ("pad", ctypes.c_void_p)]


def _guid(text):
    g = _GUID()
    hr = ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    if hr:
        raise OSError(f"CLSIDFromString failed: {hr:#x}")
    return g


def _call(obj, index, *args, argtypes=()):
    """Call vtable method `index` of COM object pointer `obj`; HRESULT failures raise OSError."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _release(obj):
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(obj)


def _qi(obj, iid):
    out = ctypes.c_void_p()
    _call(obj, 0, ctypes.byref(iid), ctypes.byref(out), argtypes=(ctypes.c_void_p, ctypes.c_void_p))
    return out.value


class _Com:
    """Per-thread COM init plus the shell link objects; use as a context manager."""

    def __enter__(self):
        ole32 = ctypes.windll.ole32
        self.inited = ole32.CoInitializeEx(None, 2) in (0, 1)  # S_OK / S_FALSE (already initialised)
        self.objs = []
        self.link = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(_guid("{00021401-0000-0000-C000-000000000046}")), None, 1,
                                    ctypes.byref(_guid("{000214F9-0000-0000-C000-000000000046}")),
                                    ctypes.byref(self.link))
        if hr:
            self.__exit__()
            raise OSError(f"CoCreateInstance(ShellLink) failed: {hr & 0xFFFFFFFF:#x}")
        self.objs.append(self.link.value)
        try:
            self.file = self._add(_qi(self.link.value, _guid("{0000010B-0000-0000-C000-000000000046}")))
            self.store = self._add(_qi(self.link.value, _guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")))
            self.key = _PROPERTYKEY(_guid("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"), 5)  # System.AppUserModel.ID
        except Exception:
            self.__exit__()
            raise
        return self

    def _add(self, obj):
        self.objs.append(obj)
        return obj

    def __exit__(self, *exc):
        for o in reversed(getattr(self, "objs", [])):
            _release(o)
        if self.inited:
            ctypes.windll.ole32.CoUninitialize()


def write_shortcut(path, target, args="", workdir="", icon="", description="", app_id=APP_ID):
    """Create or overwrite a .lnk that carries `app_id` (System.AppUserModel.ID)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    w = ctypes.c_wchar_p
    with _Com() as c:
        _call(c.link, _SL_SET_PATH, w(target), argtypes=(ctypes.c_wchar_p,))
        _call(c.link, _SL_SET_ARGS, w(args), argtypes=(ctypes.c_wchar_p,))
        _call(c.link, _SL_SET_WORKDIR, w(workdir), argtypes=(ctypes.c_wchar_p,))
        _call(c.link, _SL_SET_DESCRIPTION, w(description), argtypes=(ctypes.c_wchar_p,))
        if icon:
            _call(c.link, _SL_SET_ICON, w(icon), 0, argtypes=(ctypes.c_wchar_p, ctypes.c_int))
        buf = ctypes.create_unicode_buffer(app_id)
        pv = _PROPVARIANT(vt=_VT_LPWSTR, ptr=ctypes.addressof(buf))
        _call(c.store, _PS_SET_VALUE, ctypes.byref(c.key), ctypes.byref(pv), argtypes=(ctypes.c_void_p, ctypes.c_void_p))
        _call(c.store, _PS_COMMIT)
        _call(c.file, _PF_SAVE, w(path), True, argtypes=(ctypes.c_wchar_p, ctypes.c_int))


def read_shortcut(path):
    """{"target", "args", "app_id"} of an existing .lnk, or None if it can't be read."""
    if not os.path.exists(path):
        return None
    try:
        with _Com() as c:
            _call(c.file, _PF_LOAD, ctypes.c_wchar_p(path), 0, argtypes=(ctypes.c_wchar_p, ctypes.c_uint32))
            target, args = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(4096)
            _call(c.link, _SL_GET_PATH, target, 1024, None, 0,
                  argtypes=(ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32))
            _call(c.link, _SL_GET_ARGS, args, 4096, argtypes=(ctypes.c_wchar_p, ctypes.c_int))
            pv = _PROPVARIANT()
            _call(c.store, _PS_GET_VALUE, ctypes.byref(c.key), ctypes.byref(pv),
                  argtypes=(ctypes.c_void_p, ctypes.c_void_p))
            app_id = ctypes.wstring_at(pv.ptr) if pv.vt == _VT_LPWSTR and pv.ptr else ""
            ctypes.windll.ole32.PropVariantClear(ctypes.byref(pv))
            return {"target": target.value, "args": args.value, "app_id": app_id}
    except OSError:
        return None


def shortcut_needs_update(current, target, args, app_id=APP_ID):
    """True when a shortcut is missing or points elsewhere / lacks our app ID."""
    if not current:
        return True
    return (os.path.normcase(current.get("target", "")) != os.path.normcase(target)
            or current.get("args", "") != args or current.get("app_id") != app_id)
