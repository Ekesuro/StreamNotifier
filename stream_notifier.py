"""Stream Notifier - tray app that tells you when Twitch / Kick streamers go live.

UI: pywebview (Edge WebView2) pages in ./ui, tray icon via pystray, toasts via WinRT (win_notify.py).
Twitch: the user signs in with their Twitch account (no API keys needed); EventSub WebSockets give instant
"went live" alerts, Helix polling supplies viewers/previews. The user's own Twitch app keys still work as a fallback.
Kick: official public API with the user's own app keys (entered in Settings).
Settings and the streamer list are stored in %APPDATA%\\StreamNotifier\\config.json.
"""

import base64
import ctypes
import ctypes.wintypes as wt
import io
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import winreg
from concurrent.futures import ThreadPoolExecutor

import pystray
import websocket
import webview
from PIL import Image, ImageDraw

import kick_import
import win_notify
from version import VERSION

APP = "Stream Notifier"
FLYOUT_TITLE = "Stream Notifier - Quick view"
POPUP_TITLE = "Stream Notifier - Alert"
FROZEN = getattr(sys, "frozen", False)  # True when running as a PyInstaller .exe
HERE = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
UI_DIR = os.path.join(getattr(sys, "_MEIPASS", HERE), "ui")
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "StreamNotifier")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
ICON_PNG = os.path.join(DATA_DIR, "icon.png")
ICON_ICO = os.path.join(DATA_DIR, "icon.ico")
START_MENU_DIR = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs")
STARTUP_LNK = os.path.join(START_MENU_DIR, "Startup", "Stream Notifier.lnk")
START_MENU_LNK = os.path.join(START_MENU_DIR, "Stream Notifier.lnk")  # makes Windows list the app (priority list)
UA = "StreamNotifier/2.0 (personal desktop app)"
ALERT_STYLES = ("standard", "important")
POPUP_MODES = ("auto", "always", "off")  # auto: only when Windows would hide the toast banner
POPUP_SECONDS = (5, 8, 12)  # choices; default 8
POPUP_CORNERS = ("top-right", "top-left", "bottom-right", "bottom-left")
POPUP_MAX = 3            # alerts shown at once; older ones drop off
POPUP_CSS_W, POPUP_CARD_H, POPUP_GAP, POPUP_MARGIN = 360, 92, 8, 16
PLATFORM_LABEL = {"twitch": "Twitch", "kick": "Kick"}
DEV_LINKS = {"twitch": "https://dev.twitch.tv/console/apps", "kick": "https://kick.com/settings/developer"}
TWITCH_ID = "https://id.twitch.tv/oauth2"
FOLLOWS_SCOPE = "user:read:follows"  # only requested when the user imports their followed channels
# Client ID of the app's own Twitch application, registered with Client Type "Public".
# A Client ID is not a secret (public clients have none), so it is fine to ship it in the exe.
TWITCH_PUBLIC_CLIENT_ID = "3o48mwlklz6v0hxd9jqeeoluhp95oe"


LOG_PATH = os.path.join(DATA_DIR, "log.txt")
_log_lock = threading.Lock()


def log(msg):
    """Small diagnostic log (sign-in, token renewal, instant alerts). Never contains tokens."""
    try:
        with _log_lock:
            os.makedirs(DATA_DIR, exist_ok=True)
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 256 * 1024:
                os.replace(LOG_PATH, LOG_PATH + ".old")
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
    except OSError:
        pass


def fingerprint(secret):
    """Short hash of a token for the log, so we can tell tokens apart without writing them down."""
    import hashlib
    return hashlib.sha256((secret or "").encode()).hexdigest()[:8] if secret else "-"


def stream_url(platform, name):
    return f"https://www.twitch.tv/{name}" if platform == "twitch" else f"https://kick.com/{name}"


# ---------------------------------------------------------------- config

def load_config():
    cfg = {
        "twitch": {"client_id": "", "client_secret": ""},
        "twitch_login": {},
        "twitch_auth_error": "",  # why the last Twitch sign-in ended (shown in Settings until signing in again)
        "kick": {"client_id": "", "client_secret": ""},
        "interval": 60,
        "theme": "system",
        # "standard": normal toasts (full content; shown during Do Not Disturb only for priority-list apps)
        # "important": urgent toasts, always break through, but full screen shows only "View notification"
        "alert_style": "standard",
        "popup": "auto",  # own in-game pop-up: auto / always / off
        "popup_corner": "top-right",
        "popup_seconds": 8,
        "flyout": {"pos": None, "pinned": False},  # quick view: saved top-left [x, y] in screen pixels
        "streamers": [],  # new users start empty and add their own
    }
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        cfg.update({k: v for k, v in saved.items() if k in cfg})
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = f"{CONFIG_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    for attempt in range(5):  # a reader/scanner can hold config.json open for a moment
        try:
            os.replace(tmp, CONFIG_PATH)
            return
        except PermissionError:
            if attempt == 4:
                log("config: could not save (file in use)")
                raise
            time.sleep(0.1 * (attempt + 1))


# ---------------------------------------------------------------- APIs

def http_json(url, form=None, headers=None, body=None, method=None):
    headers = {"User-Agent": UA, **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def http_error_message(e):
    try:
        return json.loads(e.read().decode("utf-8")).get("message", "")
    except Exception:
        return ""


class OAuthApi:
    """Client-credentials (app access token) helper with automatic token refresh."""
    token_url = ""

    def __init__(self):
        self._token = None
        self._creds = None

    def headers(self, client_id, token):
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def get(self, creds, url):
        cid, secret = creds["client_id"].strip(), creds["client_secret"].strip()
        if (cid, secret) != self._creds:
            self._creds, self._token = (cid, secret), None
        for attempt in range(2):
            if not self._token:
                d = http_json(self.token_url, form={"client_id": cid, "client_secret": secret,
                                                    "grant_type": "client_credentials"})
                self._token = d["access_token"]
            try:
                return http_json(url, headers=self.headers(cid, self._token))
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    self._token = None
                    continue
                raise


def cache_bust(url):
    if not url:
        return url
    return url + ("&" if "?" in url else "?") + f"t={int(time.time() // 120)}"


class TwitchAuth:
    """Twitch credentials. Preferred: the user signs in with their Twitch account (Device Code Flow on a
    public client, so no secret ships with the app). Fallback: the user's own app keys (client credentials)."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self._app_token = None
        self._app_creds = None
        self.pending = None  # sign-in in progress: {"user_code", "uri", "device_code", ...}
        self.error = ""

    @property
    def login(self):
        return self.app.cfg.get("twitch_login") or {}

    def mode(self):
        if self.login.get("access_token"):
            return "user"
        c = self.app.cfg["twitch"]
        if c["client_id"].strip() and c["client_secret"].strip():
            return "app"
        return None

    def client_id(self):
        return self.login["client_id"] if self.mode() == "user" else self.app.cfg["twitch"]["client_id"].strip()

    def token(self):
        with self.lock:
            mode = self.mode()
            if mode == "user":
                return self.login["access_token"]
            if mode == "app":
                c = self.app.cfg["twitch"]
                creds = (c["client_id"].strip(), c["client_secret"].strip())
                if creds != self._app_creds or not self._app_token:
                    d = http_json(f"{TWITCH_ID}/token", form={"client_id": creds[0], "client_secret": creds[1],
                                                              "grant_type": "client_credentials"})
                    self._app_creds, self._app_token = creds, d["access_token"]
                return self._app_token
            raise RuntimeError("Twitch is not set up")

    def _invalidate(self, failed_token):
        """Called after a 401: refresh the token unless another thread already did."""
        with self.lock:
            if self.mode() == "user":
                if self.login.get("access_token") == failed_token:
                    self._refresh_user()
            elif self._app_token == failed_token:
                self._app_token = None

    def _refresh_user(self):
        login = self.login
        # Twitch refresh tokens are single-use. If another copy of the app (or an older run) already renewed,
        # the newer tokens are in config.json: use those instead of burning/failing with our stale one.
        disk = load_config().get("twitch_login") or {}
        if (disk.get("user_id") == login.get("user_id") and disk.get("refresh_token")
                and disk.get("refresh_token") != login.get("refresh_token")):
            with self.app.lock:
                self.app.cfg["twitch_login"] = disk
            log("twitch: picked up tokens renewed by another copy of the app")
            return
        try:
            d = http_json(f"{TWITCH_ID}/token", form={"client_id": login["client_id"], "grant_type": "refresh_token",
                                                      "refresh_token": login.get("refresh_token", "")})
        except urllib.error.HTTPError as e:
            msg = http_error_message(e)
            log(f"twitch: token renewal failed: HTTP {e.code} {msg!r} (refresh {fingerprint(login.get('refresh_token'))})")
            if e.code in (400, 401):  # refresh token expired or revoked -> user has to sign in again
                self.app.twitch_signed_out(f"Your Twitch sign-in expired ({msg or e.code}). Please sign in again.")
            raise
        except Exception as e:
            log(f"twitch: token renewal failed: {e!r}")
            raise
        new_refresh = d.get("refresh_token", login.get("refresh_token"))
        with self.app.lock:
            self.app.cfg["twitch_login"] = {**login, "access_token": d["access_token"], "refresh_token": new_refresh}
            save_config(self.app.cfg)
        saved = (load_config().get("twitch_login") or {}).get("refresh_token")
        log(f"twitch: token renewed (expires in {d.get('expires_in')} s, refresh {fingerprint(login.get('refresh_token'))}"
            f" -> {fingerprint(new_refresh)}, on disk: {fingerprint(saved)})")

    def request(self, url, method=None, body=None):
        for attempt in range(2):
            tok = self.token()
            try:
                return http_json(url, method=method, body=body,
                                 headers={"Authorization": f"Bearer {tok}", "Client-Id": self.client_id(),
                                          "Accept": "application/json"})
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    log(f"twitch: 401 from {url.split('?')[0]} ({self.mode()} token) - renewing")
                    self._invalidate(tok)
                    continue
                raise

    # ----- sign-in (Device Code Flow)
    def has_scope(self, scope):
        return self.mode() == "user" and scope in (self.login.get("scopes") or [])

    def start_signin(self, scopes=None):
        """scopes: space-separated Twitch permissions. None keeps whatever the current sign-in already has,
        so signing in again from Settings doesn't drop a permission granted for importing follows."""
        if not TWITCH_PUBLIC_CLIENT_ID:
            return {"ok": False, "error": "Twitch sign-in is not available in this build. Use your own API keys below."}
        if scopes is None:
            scopes = " ".join(self.login.get("scopes") or []) if self.mode() == "user" else ""
        try:
            d = http_json(f"{TWITCH_ID}/device", form={"client_id": TWITCH_PUBLIC_CLIENT_ID, "scopes": scopes})
        except Exception as e:
            return {"ok": False, "error": f"Could not reach Twitch ({describe_error(e)})."}
        with self.lock:
            self.error = self.app.cfg["twitch_auth_error"] = ""
            self.pending = {"user_code": d["user_code"], "uri": d["verification_uri"], "device_code": d["device_code"],
                            "interval": max(1, int(d.get("interval", 5))), "scopes": scopes,
                            "expires": time.time() + int(d.get("expires_in", 1800))}
            pending = self.pending
        webbrowser.open(pending["uri"])
        threading.Thread(target=self._wait_for_signin, args=(pending,), daemon=True).start()
        return {"ok": True}

    def cancel_signin(self):
        with self.lock:
            self.pending = None

    def _wait_for_signin(self, p):
        form = {"client_id": TWITCH_PUBLIC_CLIENT_ID, "scopes": p["scopes"], "device_code": p["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
        interval = p["interval"]
        while self.pending is p and not self.app.quitting:
            time.sleep(interval)
            if self.pending is not p:
                return
            if time.time() > p["expires"]:
                return self._signin_failed(p, "The sign-in code expired. Please try again.")
            try:
                tok = http_json(f"{TWITCH_ID}/token", form=form)
            except urllib.error.HTTPError as e:
                msg = http_error_message(e)
                if msg == "authorization_pending":
                    continue
                if msg == "slow_down":
                    interval += 5
                    continue
                return self._signin_failed(p, "Sign-in was cancelled or denied on Twitch." if e.code in (400, 403)
                                           else f"Twitch sign-in failed (HTTP {e.code}).")
            except Exception:
                continue  # network hiccup: keep trying until the code expires
            try:
                info = http_json(f"{TWITCH_ID}/validate", headers={"Authorization": f"OAuth {tok['access_token']}"})
            except Exception as e:
                return self._signin_failed(p, f"Could not read your Twitch account ({describe_error(e)}).")
            with self.lock:
                if self.pending is not p:
                    return
                self.pending = None
            log(f"twitch: signed in as {info.get('login')} (token expires in {tok.get('expires_in')} s, "
                f"refresh token: {bool(tok.get('refresh_token'))}, scopes: {info.get('scopes') or []})")
            self.app.twitch_signed_in({"client_id": TWITCH_PUBLIC_CLIENT_ID, "access_token": tok["access_token"],
                                       "refresh_token": tok.get("refresh_token", ""), "login": info.get("login", ""),
                                       "user_id": info.get("user_id", ""), "scopes": info.get("scopes") or []})
            return

    def _signin_failed(self, p, msg):
        with self.lock:
            if self.pending is p:
                self.pending, self.error = None, msg
        self.app.push_state()

    def revoke(self, login):
        try:
            http_json(f"{TWITCH_ID}/revoke", form={"client_id": login["client_id"], "token": login["access_token"]})
        except Exception:
            pass

    def info(self):
        with self.lock:
            p = self.pending
            return {"mode": self.mode(), "login": self.login.get("login", ""), "available": bool(TWITCH_PUBLIC_CLIENT_ID),
                    "can_read_follows": self.has_scope(FOLLOWS_SCOPE),
                    "pending": {"user_code": p["user_code"], "uri": p["uri"]} if p else None,
                    "error": self.error or self.app.cfg.get("twitch_auth_error", "")}


class TwitchEventSub:
    """Instant "went live" alerts over Twitch EventSub WebSockets (needs a signed-in user).
    Polling keeps running alongside it for viewer counts, previews and offline detection."""
    URL = "wss://eventsub.wss.twitch.tv/ws"
    SUBS_URL = "https://api.twitch.tv/helix/eventsub/subscriptions"

    def __init__(self, app):
        self.app = app
        self.wake = threading.Event()
        self.ws = None
        self.session_id = None
        self.subs = {}       # broadcaster user_id -> subscription id
        self.ids = {}        # login -> user_id
        self.limit_hit = False
        self.connected = False
        self.sync_lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def restart(self):
        """Drop the connection (e.g. after sign-in / sign-out); the loop reconnects if still signed in."""
        ws = self.ws
        if ws:
            try:
                ws.close()
            except Exception:
                pass
        self.wake.set()

    def _run(self):
        backoff = 5
        while not self.app.quitting:
            if self.app.twitch_auth.mode() != "user":
                self.wake.wait(3600)
                self.wake.clear()
                continue
            started = time.time()
            try:
                self._session()
            except Exception as e:
                log(f"eventsub: connection error {e!r}")
            self.connected, self.session_id, self.subs, self.limit_hit = False, None, {}, False
            self.app.push_state()
            if self.app.quitting:
                return
            backoff = 5 if time.time() - started > 120 else min(backoff * 2, 300)
            self.wake.wait(backoff)
            self.wake.clear()

    def _session(self):
        ws =websocket.create_connection(self.URL, timeout=15)
        self.ws = ws
        keepalive = 10
        try:
            while not self.app.quitting and self.app.twitch_auth.mode() == "user":
                ws.settimeout(keepalive + 10)
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    return  # no keepalive from Twitch -> reconnect
                if not raw:
                    return
                msg = json.loads(raw)
                kind = msg.get("metadata", {}).get("message_type")
                payload = msg.get("payload", {})
                if kind == "session_welcome":
                    sess = payload["session"]
                    keepalive = int(sess.get("keepalive_timeout_seconds") or 10)
                    if self.session_id is None:  # fresh connection (not a reconnect hand-over)
                        self.session_id = sess["id"]
                        self.connected = True
                        threading.Thread(target=self.sync, daemon=True).start()
                elif kind == "session_reconnect":
                    # Twitch moves us to another server; subscriptions carry over to the new connection
                    new = websocket.create_connection(payload["session"]["reconnect_url"], timeout=15)
                    old, ws, self.ws = ws, new, new
                    try:
                        old.close()
                    except Exception:
                        pass
                elif kind == "notification" and payload.get("subscription", {}).get("type") == "stream.online":
                    ev = payload.get("event", {})
                    threading.Thread(target=self.app.on_twitch_online, daemon=True,
                                     args=(ev.get("broadcaster_user_login", ""), ev.get("broadcaster_user_id", ""),
                                           ev.get("started_at", ""))).start()
                elif kind == "revocation":
                    sub = payload.get("subscription", {})
                    uid = sub.get("condition", {}).get("broadcaster_user_id")
                    if uid and self.subs.get(uid) == sub.get("id"):
                        self.subs.pop(uid, None)
        finally:
            try:
                ws.close()
            except Exception:
                pass
            self.ws = None

    def sync(self):
        """Make the subscriptions match the Twitch streamers that have notifications on."""
        with self.sync_lock:
            sid = self.session_id
            if not sid or self.app.twitch_auth.mode() != "user":
                return
            auth = self.app.twitch_auth
            with self.app.lock:
                wanted = [s["name"] for s in self.app.cfg["streamers"] if s["platform"] == "twitch" and s["notify"]]
            try:
                missing = [n for n in wanted if n not in self.ids]
                for i in range(0, len(missing), 100):
                    q = "&".join("login=" + urllib.parse.quote(n) for n in missing[i:i + 100])
                    for u in auth.request("https://api.twitch.tv/helix/users?" + q)["data"]:
                        self.ids[u["login"].lower()] = u["id"]
            except Exception:
                pass
            wanted_ids = {self.ids[n] for n in wanted if n in self.ids}
            for uid in [u for u in self.subs if u not in wanted_ids]:
                try:
                    auth.request(f"{self.SUBS_URL}?id={self.subs[uid]}", method="DELETE")
                except Exception:
                    pass
                self.subs.pop(uid, None)
                self.limit_hit = False
            for uid in wanted_ids - set(self.subs):
                if self.session_id != sid:
                    return
                try:
                    r = auth.request(self.SUBS_URL, method="POST", body={
                        "type": "stream.online", "version": "1", "condition": {"broadcaster_user_id": uid},
                        "transport": {"method": "websocket", "session_id": sid}})
                    self.subs[uid] = r["data"][0]["id"]
                except urllib.error.HTTPError as e:
                    log(f"eventsub: subscribe failed HTTP {e.code} {http_error_message(e)!r}")
                    if e.code in (429, 400, 403):  # per-user subscription limit reached: polling covers the rest
                        self.limit_hit = True
                        break
                except Exception as e:
                    log(f"eventsub: subscribe failed {e!r}")
            log(f"eventsub: {len(self.subs)} of {len(wanted)} channels subscribed")
        self.app.push_state()

    def info(self):
        with self.app.lock:
            wanted = sum(1 for s in self.app.cfg["streamers"] if s["platform"] == "twitch" and s["notify"])
        return {"connected": self.connected, "instant": len(self.subs), "wanted": wanted, "limit": self.limit_hit}


class TwitchApi:
    def __init__(self, auth):
        self.auth = auth
        self.user_ids = {}  # login -> broadcaster id (filled by check)

    def schedule(self, user_id):
        """Upcoming (non-cancelled) schedule segments and vacation; empty if the streamer has no schedule."""
        try:
            d = self.auth.request("https://api.twitch.tv/helix/schedule?first=5&broadcaster_id="
                                  + urllib.parse.quote(user_id))["data"]
        except urllib.error.HTTPError as e:
            if e.code == 404:  # "schedule was not found" / "segments were not found"
                return {"segments": [], "vacation": None}
            raise
        segs = [{"start": s["start_time"], "end": s.get("end_time") or "", "title": s.get("title") or "",
                 "game": (s.get("category") or {}).get("name") or ""}
                for s in d.get("segments") or [] if not s.get("canceled_until")]
        vac = d.get("vacation")
        return {"segments": segs[:3], "vacation": {"start": vac["start_time"], "end": vac["end_time"]} if vac else None}

    def followed(self, user_id):
        """Channels the signed-in user follows (needs user:read:follows), with avatars, A-Z."""
        follows, cursor = [], ""
        while True:
            d = self.auth.request("https://api.twitch.tv/helix/channels/followed?first=100&user_id="
                                  + urllib.parse.quote(user_id) + (f"&after={cursor}" if cursor else ""))
            follows += d.get("data") or []
            cursor = (d.get("pagination") or {}).get("cursor")
            if not cursor or len(follows) >= 2000:
                break
        avatars = {}
        ids = [f["broadcaster_id"] for f in follows]
        for i in range(0, len(ids), 100):
            q = "&".join("id=" + x for x in ids[i:i + 100])
            for u in self.auth.request("https://api.twitch.tv/helix/users?" + q).get("data") or []:
                avatars[u["id"]] = u.get("profile_image_url", "")
        out = [{"login": f["broadcaster_login"].lower(), "display": f["broadcaster_name"],
                "avatar": avatars.get(f["broadcaster_id"], "")} for f in follows]
        return sorted(out, key=lambda c: c["display"].lower())

    def channel_info(self, user_id):
        d = self.auth.request("https://api.twitch.tv/helix/channels?broadcaster_id=" + urllib.parse.quote(user_id))
        return (d.get("data") or [{}])[0]

    def check(self, names):
        out = {}
        for i in range(0, len(names), 100):
            chunk = names[i:i + 100]
            q = "&".join("login=" + urllib.parse.quote(n) for n in chunk)
            users = {u["login"].lower(): u for u in self.auth.request("https://api.twitch.tv/helix/users?" + q)["data"]}
            q = "&".join("user_login=" + urllib.parse.quote(n) for n in chunk)
            live = {s["user_login"].lower(): s
                    for s in self.auth.request("https://api.twitch.tv/helix/streams?first=100&" + q)["data"]}
            for n in chunk:
                u = users.get(n)
                if not u:
                    out[n] = {"state": "notfound"}
                    continue
                self.user_ids[n] = u["id"]
                base = {"display": u["display_name"], "avatar": u.get("profile_image_url", "")}
                s = live.get(n)
                if s:
                    thumb = (s.get("thumbnail_url") or "").replace("{width}", "640").replace("{height}", "360")
                    out[n] = {**base, "state": "live", "title": s.get("title", ""), "game": s.get("game_name", ""),
                              "viewers": s.get("viewer_count", 0), "started": s.get("started_at", ""),
                              "thumb": cache_bust(thumb)}
                else:
                    out[n] = {**base, "state": "offline"}
        return out


class KickApi(OAuthApi):
    token_url = "https://id.kick.com/oauth/token"

    def __init__(self):
        super().__init__()
        self._avatars = {}  # broadcaster_user_id -> picture url ("" = unavailable)
        self._names = {}    # broadcaster_user_id -> username as Kick shows it

    def _load_avatars(self, creds, ids):
        missing = [i for i in ids if i not in self._avatars]
        if not missing:
            return
        try:
            for j in range(0, len(missing), 50):
                q = "&".join(f"id={i}" for i in missing[j:j + 50])
                for u in self.get(creds, "https://api.kick.com/public/v1/users?" + q).get("data") or []:
                    self._avatars[u.get("user_id")] = u.get("profile_picture") or ""
                    if u.get("name"):
                        self._names[u.get("user_id")] = u["name"]
        except Exception:
            pass
        for i in missing:
            self._avatars.setdefault(i, "")

    def _channels(self, creds, slugs):
        q = "&".join("slug=" + urllib.parse.quote(n) for n in slugs)
        try:
            return self.get(creds, "https://api.kick.com/public/v1/channels?" + q).get("data") or []
        except urllib.error.HTTPError as e:
            if e.code != 400 or len(slugs) == 1:
                raise
        # one odd slug can make Kick reject the whole request: ask one by one, skipping the rejected ones
        out = []
        for n in slugs:
            try:
                out += self._channels(creds, [n])
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
        return out

    def lookup(self, creds, slugs):
        """Which of these slugs are real Kick channels: {slug: {"login", "display", "avatar"}}."""
        slugs = list(dict.fromkeys(s.lower() for s in slugs if s))
        out = {}
        for i in range(0, len(slugs), 50):
            data = self._channels(creds, slugs[i:i + 50])
            self._load_avatars(creds, [c.get("broadcaster_user_id") for c in data if c.get("broadcaster_user_id")])
            for c in data:
                slug = (c.get("slug") or "").lower()
                if slug:
                    uid = c.get("broadcaster_user_id")
                    out[slug] = {"login": slug, "display": self._names.get(uid) or c.get("slug"),
                                 "avatar": self._avatars.get(uid, "")}
        return out

    def check(self, creds, names):
        out = {}
        for i in range(0, len(names), 50):
            chunk = names[i:i + 50]
            q = "&".join("slug=" + urllib.parse.quote(n) for n in chunk)
            data = self.get(creds, "https://api.kick.com/public/v1/channels?" + q).get("data") or []
            found = {(c.get("slug") or "").lower(): c for c in data}
            self._load_avatars(creds, [c.get("broadcaster_user_id") for c in data if c.get("broadcaster_user_id")])
            for n in chunk:
                c = found.get(n)
                if not c:
                    out[n] = {"state": "notfound"}
                    continue
                base = {"display": c.get("slug", n), "avatar": self._avatars.get(c.get("broadcaster_user_id"), "")}
                s = c.get("stream") or {}
                if s.get("is_live"):
                    out[n] = {**base, "state": "live", "title": c.get("stream_title", ""),
                              "game": (c.get("category") or {}).get("name", ""),
                              "viewers": s.get("viewer_count", 0), "started": s.get("start_time", ""),
                              "thumb": cache_bust(s.get("thumbnail") or c.get("banner_picture") or "")}
                else:
                    out[n] = {**base, "state": "offline"}
        return out


def describe_error(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (400, 401, 403):
            return f"API key problem (HTTP {e.code}) - check Settings"
        return f"Server error (HTTP {e.code})"
    if isinstance(e, urllib.error.URLError):
        return "No internet connection"
    return type(e).__name__


# ---------------------------------------------------------------- Windows helpers

# Own handle (not ctypes.windll.user32) so the argtypes below don't affect pywebview's calls.
# Without argtypes, HWND_TOPMOST (-1) is passed as a 32-bit int and SetWindowPos silently fails.
user32 = ctypes.WinDLL("user32")
dwmapi = ctypes.windll.dwmapi
_HWND = wt.HWND
for _name, _args, _res in (
        ("FindWindowW", [wt.LPCWSTR, wt.LPCWSTR], _HWND),
        ("GetForegroundWindow", [], _HWND),
        ("SetForegroundWindow", [_HWND], wt.BOOL),
        ("ShowWindow", [_HWND, ctypes.c_int], wt.BOOL),
        ("SetWindowPos", [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT], wt.BOOL),
        ("GetWindowLongW", [_HWND, ctypes.c_int], ctypes.c_long),
        ("SetWindowLongW", [_HWND, ctypes.c_int, ctypes.c_long], ctypes.c_long),
        ("GetWindowRect", [_HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
        ("GetDpiForWindow", [_HWND], wt.UINT),
        ("GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)):
    _f = getattr(user32, _name)
    _f.argtypes, _f.restype = _args, _res
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x20, 0x40
GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x80, 0x40000
VK_LBUTTON = 0x01
user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
user32.MonitorFromPoint.restype = ctypes.c_void_p
user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.MonitorFromWindow.argtypes = [_HWND, wt.DWORD]
user32.MonitorFromWindow.restype = ctypes.c_void_p
WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x08000000, 0x8


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def monitor_work_area(x, y):
    """Work area (screen minus taskbar) of the monitor nearest to the point."""
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    user32.GetMonitorInfoW(user32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2), ctypes.byref(mi))  # NEAREST
    return mi.rcWork


def foreground_monitor():
    """(area, scale) of the monitor the foreground window (e.g. the game) is on. The whole monitor when that
    window covers it (a full-screen game hides the taskbar), else the work area, so a bottom corner stays
    above the taskbar."""
    fg = user32.GetForegroundWindow()
    hmon = user32.MonitorFromWindow(fg, 2)  # MONITOR_DEFAULTTONEAREST
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
    r, m = window_rect(fg), mi.rcMonitor
    covers = r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom
    scale = 1.0
    try:
        dx, dy = wt.UINT(), wt.UINT()
        if ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(hmon), 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
            scale = dx.value / 96 or 1.0
    except Exception:
        pass
    return (mi.rcMonitor if covers else mi.rcWork), scale


def popup_rect(area, scale, count, corner="top-right"):
    """(x, y, w, h) in pixels for `count` stacked alert cards in a corner of the area."""
    w = int(POPUP_CSS_W * scale)
    h = int((count * POPUP_CARD_H + max(0, count - 1) * POPUP_GAP) * scale)
    m = int(POPUP_MARGIN * scale)
    x = area.left + m if corner.endswith("left") else area.right - w - m
    y = area.bottom - h - m if corner.startswith("bottom") else area.top + m
    return x, y, w, h


def popup_wanted(mode, state_code):
    """Should the own pop-up show? Never over an exclusive full-screen (Direct3D) game: nothing can draw
    over it, and a topmost window can make some games minimise."""
    if mode == "off" or state_code == win_notify.QUNS_D3D_FULL_SCREEN:
        return False
    if mode == "always":
        return True
    return state_code in (win_notify.QUNS_BUSY, win_notify.QUNS_PRESENTATION)  # Windows hides banners then


def window_rect(hwnd):
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r


def find_hwnd(title):
    return user32.FindWindowW(None, title)


def dwm_set(hwnd, attr, value):
    v = ctypes.c_int(value)
    dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))


def window_scale(hwnd):
    try:
        return user32.GetDpiForWindow(hwnd) / 96 or 1.0
    except Exception:
        return 1.0


def work_area():
    r = wt.RECT()
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
    return r


def system_uses_dark():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def system_uses_24h():
    """Follow the Windows regional time format (e.g. "H:mm" vs "h:mm tt")."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International") as k:
            return "H" in winreg.QueryValueEx(k, "sShortTime")[0]
    except OSError:
        return True


def make_icon(live=False, size=64):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size
    d.rounded_rectangle((s * 0.03, s * 0.1, s * 0.97, s * 0.84), radius=s * 0.19, fill=(124, 77, 255))
    d.polygon([(s * 0.38, s * 0.26), (s * 0.38, s * 0.62), (s * 0.68, s * 0.44)], fill="white")
    if live:
        d.ellipse((s * 0.6, s * 0.6, s * 0.98, s * 0.98), fill=(34, 197, 94), outline="white", width=max(2, s // 21))
    return img


def startup_enabled():
    return os.path.exists(STARTUP_LNK)


def launch_command(hidden):
    """(target, arguments) that start this app: the .exe, or pythonw + this script when run from source."""
    extra = "--hidden" if hidden else ""
    if FROZEN:
        return sys.executable, extra
    target = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(target):
        target = sys.executable
    return target, f'"{os.path.abspath(__file__)}" {extra}'.strip()


def write_app_shortcut(path, hidden):
    target, args = launch_command(hidden)
    win_notify.write_shortcut(path, target, args, workdir=HERE, icon=ICON_ICO, description=APP)


def set_startup(enable):
    if not enable:
        if os.path.exists(STARTUP_LNK):
            os.remove(STARTUP_LNK)
        return
    write_app_shortcut(STARTUP_LNK, hidden=True)


def sync_shortcuts():
    """Start menu shortcut (always) and startup shortcut (if enabled) must start this exe and carry our
    AppUserModelID, or Windows won't offer the app on its priority notifications list."""
    for path, hidden, wanted in ((START_MENU_LNK, False, True), (STARTUP_LNK, True, startup_enabled())):
        if not wanted:
            continue
        target, args = launch_command(hidden)
        try:
            if win_notify.shortcut_needs_update(win_notify.read_shortcut(path), target, args):
                write_app_shortcut(path, hidden)
                log(f"app: shortcut updated: {os.path.basename(os.path.dirname(path))}\\{os.path.basename(path)}")
        except Exception as e:
            log(f"app: could not write shortcut {path}: {e!r}")
    shortcuts = {"start menu": win_notify.read_shortcut(START_MENU_LNK)}
    if startup_enabled():
        shortcuts["startup"] = win_notify.read_shortcut(STARTUP_LNK)
    log("app: identity: " + win_notify.identity_report(shortcuts))


def parse_streamer(text, default_platform):
    text = (text or "").strip()
    m = re.search(r"(twitch\.tv|kick\.com)/(?:popout/)?([A-Za-z0-9_\-]+)", text, re.I)
    if m:
        return ("twitch" if "twitch" in m.group(1).lower() else "kick"), m.group(2).lower()
    name = text.lstrip("@").lower()
    if re.fullmatch(r"[a-z0-9_\-]{2,30}", name):
        return default_platform, name
    return None


# ---------------------------------------------------------------- JS bridge

class JsApi:
    """Methods callable from the web UI as window.pywebview.api.<name>(...)."""

    def __init__(self, app):
        self._app = app

    def ready(self, which):
        self._app.on_page_ready(which)

    def get_state(self):
        return self._app.state()

    def add_streamer(self, text, platform):
        return self._app.add_streamer(text, platform)

    def remove_streamer(self, platform, name):
        self._app.remove_streamer(platform, name)

    def toggle_notify(self, platform, name):
        self._app.toggle_notify(platform, name)

    def open_stream(self, platform, name):
        webbrowser.open(stream_url(platform, name))
        self._app.dismiss_flyout()

    def open_dev_console(self, platform):
        if platform in DEV_LINKS:
            webbrowser.open(DEV_LINKS[platform])

    def open_notification_settings(self):
        self._app.open_notification_settings()

    def send_test_alert(self, delay=10, style=None, popup=None, corner=None, seconds=None):
        self._app.send_test_alert(delay, style, popup, corner, seconds)

    def refresh(self):
        self._app.wake.set()

    def twitch_signin(self):
        r = self._app.twitch_auth.start_signin()
        self._app.push_state()
        return r

    def twitch_allow_follows(self):
        """Sign in again, adding the read-only 'followed channels' permission."""
        r = self._app.twitch_auth.start_signin(FOLLOWS_SCOPE)
        self._app.push_state()
        return r

    def twitch_follows(self):
        return self._app.twitch_follows()

    def add_streamers(self, platform, names):
        return self._app.add_streamers(platform, names)

    def kick_read_screenshot(self, data_url):
        return self._app.kick_read_screenshot(data_url)

    def kick_check_names(self, text):
        return self._app.kick_check_names(text)

    def twitch_cancel_signin(self):
        self._app.twitch_auth.cancel_signin()
        self._app.push_state()

    def twitch_open_activate(self):
        p = self._app.twitch_auth.pending
        webbrowser.open(p["uri"] if p else "https://www.twitch.tv/activate")

    def twitch_signout(self):
        self._app.twitch_signed_out()

    def get_settings(self):
        return self._app.get_settings()

    def save_settings(self, settings):
        return self._app.save_settings(settings)

    def set_theme(self, theme):
        self._app.set_theme(theme)

    def set_dark(self, dark):
        self._app.set_titlebar_dark(bool(dark))

    def flyout_size(self, width, height):
        self._app.set_flyout_size(width, height)

    def hide_flyout(self):
        self._app.hide_flyout()

    def flyout_pin(self, pinned):
        self._app.set_flyout_pinned(bool(pinned))

    def open_main(self, page=""):
        self._app.show_main(page)

    def popup_open(self, alert_id):
        self._app.popup_open(alert_id)

    def popup_close(self, alert_id):
        self._app.popup_close(alert_id)

    def quit(self):
        threading.Thread(target=self._app.quit, daemon=True).start()


# ---------------------------------------------------------------- app

class App:
    def __init__(self, start_hidden):
        os.makedirs(DATA_DIR, exist_ok=True)
        make_icon(size=128).save(ICON_PNG)
        make_icon(size=256).save(ICON_ICO, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
        try:
            win_notify.register_app_id(APP, ICON_PNG)
        except OSError as e:
            log(f"app: could not register app ID: {e!r}")
        threading.Thread(target=sync_shortcuts, daemon=True).start()
        self.cfg = load_config()
        save_config(self.cfg)
        log(f"app: started {VERSION} (pid {os.getpid()}, {'exe' if FROZEN else 'source'}), "
            f"twitch signed in: {bool(self.cfg['twitch_login'].get('access_token'))}, "
            f"refresh {fingerprint(self.cfg['twitch_login'].get('refresh_token'))}")
        self.lock = threading.RLock()
        self.status = {}
        self.last_check = None
        self.wake = threading.Event()
        self.quitting = False
        self.ready_pages = set()
        self.flyout_css = (340, 420)
        self.flyout_visible = False
        self.flyout_hidden_at = 0.0
        self.tray = None
        self.twitch_auth = TwitchAuth(self)
        self.twitch, self.kick = TwitchApi(self.twitch_auth), KickApi()
        self.eventsub = TwitchEventSub(self)
        self.schedules = {}  # twitch login -> {"segments", "vacation", "next_fetch"}
        self.schedule_wake = threading.Event()
        self.clock24 = system_uses_24h()

        api = JsApi(self)
        dark = self.effective_dark()
        self.main = webview.create_window(
            APP, url=os.path.join(UI_DIR, "main.html"), js_api=api, width=1180, height=760,
            min_size=(560, 420), hidden=start_hidden and self.has_any_keys(),
            background_color="#0f0f12" if dark else "#f4f4f6")
        # x/y given so Windows doesn't re-center it on first show; position_flyout() places it properly
        self.flyout = webview.create_window(
            FLYOUT_TITLE, url=os.path.join(UI_DIR, "flyout.html"), js_api=api, width=340, height=420, x=0, y=0,
            frameless=True, easy_drag=False, resizable=False, on_top=False, hidden=True,
            background_color="#1a1a1f" if dark else "#ffffff")
        self.flyout_xy = None  # where position_flyout() last put it (to notice user drags)
        # Own in-game alert: never takes focus (focus=False + WS_EX_NOACTIVATE), shown top right of the game's monitor
        self.popup = webview.create_window(
            POPUP_TITLE, url=os.path.join(UI_DIR, "popup.html"), js_api=api, width=POPUP_CSS_W, height=POPUP_CARD_H,
            x=0, y=0, frameless=True, easy_drag=False, resizable=False, on_top=True, hidden=True, focus=False,
            background_color="#1a1a1f")
        self.popup_alerts = []  # [{"id", "until", ...card fields}]
        self.popup_visible = False
        self.popup_shown_once = False
        self.popup_lock = threading.Lock()
        self.main.events.closing += self.on_main_closing

    # ----- state
    def kick_ready(self):
        return bool(self.cfg["kick"]["client_id"] and self.cfg["kick"]["client_secret"])

    def has_any_keys(self):
        return bool(self.twitch_auth.mode()) or self.kick_ready()

    # ----- Twitch sign-in
    def twitch_signed_in(self, login):
        try:
            with self.lock:
                old = self.cfg.get("twitch_login") or {}
                self.cfg["twitch_login"] = login
                self.cfg["twitch_auth_error"] = ""
                save_config(self.cfg)
            log(f"twitch: sign-in saved to config (refresh {fingerprint(login.get('refresh_token'))})")
        except Exception:
            import traceback
            log("twitch: saving sign-in FAILED\n" + traceback.format_exc())
            raise
        if old.get("access_token") and old.get("access_token") != login.get("access_token"):
            threading.Thread(target=self.twitch_auth.revoke, args=(old,), daemon=True).start()  # replaced sign-in
        self.eventsub.restart()
        self.push_state()
        self.wake.set()

    def twitch_signed_out(self, error=""):
        log(f"twitch: signed out ({error or 'by user'})")
        with self.lock:
            login = self.cfg.get("twitch_login") or {}
            self.cfg["twitch_login"] = {}
            self.cfg["twitch_auth_error"] = error
            save_config(self.cfg)
        log("twitch: sign-out saved to config")
        self.twitch_auth.error = error
        if login.get("access_token") and not error:
            threading.Thread(target=self.twitch_auth.revoke, args=(login,), daemon=True).start()
        self.eventsub.restart()
        self.push_state()
        self.wake.set()

    def on_twitch_online(self, login, user_id, started):
        """EventSub says a stream just started: alert right away instead of waiting for the next poll."""
        log(f"eventsub: {login} went live")
        key = ("twitch", (login or "").lower())
        with self.lock:
            entry = next((s for s in self.cfg["streamers"] if (s["platform"], s["name"]) == key), None)
            prev = self.status.get(key, {})
        if not entry or prev.get("state") == "live":
            return
        try:
            ch = self.twitch.channel_info(user_id)
        except Exception:
            ch = {}
        st = {"display": prev.get("display") or ch.get("broadcaster_name") or login, "avatar": prev.get("avatar", ""),
              "state": "live", "title": ch.get("title", ""), "game": ch.get("game_name", ""), "viewers": 0,
              "started": started, "thumb": "", "pending_until": time.time() + 300}
        with self.lock:
            if self.status.get(key, {}).get("state") == "live":
                return
            self.status[key] = st
            notify = entry["notify"]
        if notify:
            self.notify(key, st)
        self.push_state()
        t = threading.Timer(90, self.wake.set)  # fetch viewers + preview once Twitch lists the stream
        t.daemon = True
        t.start()

    def effective_dark(self):
        t = self.cfg.get("theme", "system")
        return t == "dark" or (t == "system" and system_uses_dark())

    def twitch_info(self):
        # Must not be called while holding self.lock (TwitchAuth takes its own lock first, then self.lock)
        return {**self.twitch_auth.info(), "eventsub": self.eventsub.info()}

    def state(self):
        twitch = self.twitch_info()
        with self.lock:
            items = []
            for s in self.cfg["streamers"]:
                st = self.status.get((s["platform"], s["name"]), {"state": "checking"})
                sch = self.schedules.get(s["name"]) if s["platform"] == "twitch" else None
                items.append({**st, "platform": s["platform"], "name": s["name"], "notify": s["notify"],
                              "url": stream_url(s["platform"], s["name"]),
                              "schedule": sch["segments"] if sch else [],
                              "vacation": sch["vacation"] if sch else None})
            return {"streamers": items, "theme": self.cfg.get("theme", "system"),
                    "last_check": self.last_check, "has_keys": self.has_any_keys(),
                    "flyout_pinned": bool(self.cfg["flyout"].get("pinned")), "clock24": self.clock24,
                    "twitch_auth": twitch, "kick_ready": self.kick_ready()}

    def push_state(self):
        payload = json.dumps(self.state())
        for which, win in (("main", self.main), ("flyout", self.flyout)):
            if which in self.ready_pages:
                threading.Thread(target=self._eval, args=(win, f"window.onState && window.onState({payload})"),
                                 daemon=True).start()
        self.update_tray()

    @staticmethod
    def _eval(win, js):
        try:
            win.evaluate_js(js)
        except Exception:
            pass

    def on_page_ready(self, which):
        self.ready_pages.add(which)
        if which == "main" and not self.has_any_keys():
            threading.Thread(target=self._eval, args=(self.main, "window.openSettings && openSettings(true)"),
                             daemon=True).start()

    # ----- streamer list
    def add_streamer(self, text, platform):
        parsed = parse_streamer(text, platform if platform in PLATFORM_LABEL else "twitch")
        if not parsed:
            return {"ok": False, "error": "Paste a twitch.tv / kick.com link or type a channel name."}
        plat, name = parsed
        with self.lock:
            if any(s["platform"] == plat and s["name"] == name for s in self.cfg["streamers"]):
                return {"ok": False, "error": f"{name} ({PLATFORM_LABEL[plat]}) is already in your list."}
            self.cfg["streamers"].append({"platform": plat, "name": name, "notify": True})
            save_config(self.cfg)
        self.push_state()
        self.wake.set()
        self.sync_eventsub(plat)
        return {"ok": True, "platform": plat, "name": name}

    def add_streamers(self, platform, names):
        """Bulk add (import). Skips channels already in the list."""
        if platform not in PLATFORM_LABEL:
            return {"ok": False, "error": "Unknown platform"}
        added = []
        with self.lock:
            have = {(s["platform"], s["name"]) for s in self.cfg["streamers"]}
            for n in names:
                n = str(n).strip().lower()
                if re.fullmatch(r"[a-z0-9_\-]{2,30}", n) and (platform, n) not in have:
                    self.cfg["streamers"].append({"platform": platform, "name": n, "notify": True})
                    have.add((platform, n))
                    added.append(n)
            if added:
                save_config(self.cfg)
        if added:
            self.push_state()
            self.wake.set()
            self.sync_eventsub(platform)
        return {"ok": True, "added": len(added)}

    def twitch_follows(self):
        auth = self.twitch_auth
        if not auth.has_scope(FOLLOWS_SCOPE):
            return {"ok": False, "need_permission": True}
        try:
            channels = self.twitch.followed(auth.login["user_id"])
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):  # permission withdrawn on twitch.tv
                return {"ok": False, "need_permission": True}
            return {"ok": False, "error": f"Could not load your follows ({describe_error(e)})."}
        except Exception as e:
            return {"ok": False, "error": f"Could not load your follows ({describe_error(e)})."}
        with self.lock:
            have = {s["name"] for s in self.cfg["streamers"] if s["platform"] == "twitch"}
        for c in channels:
            c["added"] = c["login"] in have
        return {"ok": True, "login": auth.login.get("login", ""), "channels": channels}

    # ----- import Kick follows (Kick has no follows API: names come from a screenshot or are typed)
    def kick_read_screenshot(self, data_url):
        if not self.kick_ready():
            return {"ok": False, "need_keys": True}
        try:
            img = Image.open(io.BytesIO(base64.b64decode(str(data_url).split(",", 1)[-1])))
            img.load()
        except Exception:
            return {"ok": False, "error": "That file isn't a picture Stream Notifier can read (use PNG or JPG)."}
        try:
            lines = kick_import.ocr_lines(img)
        except kick_import.OcrUnavailable as e:
            log(f"kick import: OCR unavailable ({e})")
            return {"ok": False, "error": str(e), "no_ocr": True}
        except Exception as e:
            log(f"kick import: OCR failed ({type(e).__name__}: {e})")
            return {"ok": False, "error": "Couldn't read text from that picture. Try again or type the names instead."}
        names = kick_import.extract_names(lines)
        log(f"kick import: screenshot {img.width}x{img.height}, {len(lines)} text lines, {len(names)} possible names")
        if not names:
            return {"ok": True, "channels": [], "unmatched": [], "read": 0}
        r = self.kick_match(names, fix_ocr=True)
        r["read"] = len(names)
        return r

    def kick_check_names(self, text):
        names = kick_import.parse_typed_names(text)
        if not names:
            return {"ok": False, "error": "Type at least one Kick channel name or kick.com link."}
        return self.kick_match(names, fix_ocr=False)

    def kick_match(self, names, fix_ocr):
        """Check names against Kick. A name OCR may have misread (l/I/1, O/0 ...) is retried with those
        letters swapped; such matches come back with corrected=True so the UI doesn't tick them by itself."""
        if not self.kick_ready():
            return {"ok": False, "need_keys": True}
        creds = dict(self.cfg["kick"])
        tries = {n: kick_import.slug_variants(n) for n in names}
        fixes = {}
        try:
            found = self.kick.lookup(creds, [v for vs in tries.values() for v in vs])
            if fix_ocr:
                fixes = {n: kick_import.ocr_fix_variants(n) for n in names
                         if not any(v in found for v in tries[n])}
                if fixes:
                    found.update(self.kick.lookup(creds, [v for vs in fixes.values() for v in vs]))
        except Exception as e:
            return {"ok": False, "error": f"Could not check the names on Kick ({describe_error(e)})."}
        with self.lock:
            have = {s["name"] for s in self.cfg["streamers"] if s["platform"] == "kick"}
        channels, unmatched, seen = [], [], set()
        for n in names:
            hit = next((found[v] for v in tries[n] if v in found), None)
            corrected = False
            if not hit:
                hit = next((found[v] for v in fixes.get(n, []) if v in found), None)
                corrected = bool(hit)
            if not hit:
                unmatched.append(n)
            elif hit["login"] not in seen:
                seen.add(hit["login"])
                channels.append({**hit, "added": hit["login"] in have, "read_as": n, "corrected": corrected})
        log(f"kick import: {len(names)} names checked, {len(channels)} found, {len(unmatched)} not found")
        return {"ok": True, "channels": channels, "unmatched": unmatched}

    def remove_streamer(self, platform, name):
        with self.lock:
            self.cfg["streamers"] = [s for s in self.cfg["streamers"]
                                     if not (s["platform"] == platform and s["name"] == name)]
            self.status.pop((platform, name), None)
            if platform == "twitch":
                self.schedules.pop(name, None)
            save_config(self.cfg)
        self.push_state()
        self.sync_eventsub(platform)

    def toggle_notify(self, platform, name):
        with self.lock:
            for s in self.cfg["streamers"]:
                if s["platform"] == platform and s["name"] == name:
                    s["notify"] = not s["notify"]
            save_config(self.cfg)
        self.push_state()
        self.sync_eventsub(platform)

    def sync_eventsub(self, platform):
        if platform == "twitch":
            threading.Thread(target=self.eventsub.sync, daemon=True).start()

    # ----- settings
    def get_settings(self):
        twitch = self.twitch_info()
        with self.lock:
            return {"twitch": dict(self.cfg["twitch"]), "kick": dict(self.cfg["kick"]), "twitch_auth": twitch,
                    "interval": self.cfg["interval"], "theme": self.cfg.get("theme", "system"),
                    "alert_style": self.alert_style(), "popup": self.popup_mode(),
                    "popup_corner": self.popup_corner(), "popup_seconds": self.popup_seconds(),
                    "startup": startup_enabled(), "notifications_blocked": win_notify.notifications_blocked()}

    def save_settings(self, s):
        with self.lock:
            for plat in ("twitch", "kick"):
                for field in ("client_id", "client_secret"):
                    self.cfg[plat][field] = str((s.get(plat) or {}).get(field, "")).strip()
            try:
                self.cfg["interval"] = max(30, min(900, int(s.get("interval", 60))))
            except (TypeError, ValueError):
                self.cfg["interval"] = 60
            if s.get("theme") in ("system", "light", "dark"):
                self.cfg["theme"] = s["theme"]
            if s.get("alert_style") in ALERT_STYLES:
                self.cfg["alert_style"] = s["alert_style"]
            if s.get("popup") in POPUP_MODES:
                self.cfg["popup"] = s["popup"]
            if s.get("popup_corner") in POPUP_CORNERS:
                self.cfg["popup_corner"] = s["popup_corner"]
            try:
                if int(s.get("popup_seconds")) in POPUP_SECONDS:
                    self.cfg["popup_seconds"] = int(s["popup_seconds"])
            except (TypeError, ValueError):
                pass
            save_config(self.cfg)
        error = None
        try:
            if bool(s.get("startup")) != startup_enabled():
                set_startup(bool(s.get("startup")))
        except Exception as e:
            error = f"Could not change the startup setting: {e}"
        self.push_state()
        self.wake.set()
        return {"ok": error is None, "error": error}

    def set_theme(self, theme):
        if theme not in ("system", "light", "dark"):
            return
        with self.lock:
            self.cfg["theme"] = theme
            save_config(self.cfg)
        self.push_state()

    def set_titlebar_dark(self, dark):
        hwnd = find_hwnd(APP)
        if hwnd:
            dwm_set(hwnd, 20, 1 if dark else 0)  # DWMWA_USE_IMMERSIVE_DARK_MODE
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)

    # ----- polling
    def poll_loop(self):
        while not self.quitting:
            with self.lock:
                streamers = [dict(s) for s in self.cfg["streamers"]]
                creds = {p: dict(self.cfg[p]) for p in ("twitch", "kick")}
                interval = self.cfg["interval"]
            results = {}
            checks = (("twitch", self.twitch_auth.mode(), lambda names: self.twitch.check(names)),
                      ("kick", self.kick_ready(), lambda names: self.kick.check(creds["kick"], names)))
            for plat, ready, check in checks:
                names = [s["name"] for s in streamers if s["platform"] == plat]
                if not names:
                    continue
                if not ready:
                    results.update({(plat, n): {"state": "nokeys"} for n in names})
                    continue
                try:
                    results.update({(plat, n): st for n, st in check(names).items()})
                except Exception as e:
                    err = describe_error(e)
                    results.update({(plat, n): {"state": "error", "error": err} for n in names})
            self.apply_results(results)
            self.schedule_wake.set()  # schedules are fetched on their own thread, never delaying status checks
            self.wake.wait(interval)
            self.wake.clear()

    SCHEDULE_WORKERS = 4      # parallel schedule requests
    SCHEDULE_BATCH = 100      # schedules per round, and at most one round every SCHEDULE_GAP seconds:
    SCHEDULE_GAP = 15         # <= 400 requests/min, leaving room under Twitch's 800/min for status checks

    def schedule_loop(self):
        """Twitch schedules change rarely: fetch each about every 30 min (5 min after an error).
        Runs apart from poll_loop so hundreds of channels don't hold up live checks."""
        with ThreadPoolExecutor(max_workers=self.SCHEDULE_WORKERS, thread_name_prefix="schedule") as pool:
            while not self.quitting:
                started, more = time.time(), False
                try:
                    more = self.refresh_schedules(pool)
                except Exception as e:
                    log(f"schedules: refresh failed {e!r}")
                # Wait for the next poll (or 10 min), but never start rounds closer than SCHEDULE_GAP apart
                if not more:
                    self.schedule_wake.wait(600)
                time.sleep(max(0.0, started + self.SCHEDULE_GAP - time.time()))
                self.schedule_wake.clear()

    def refresh_schedules(self, pool):
        """Fetch one batch of due schedules in parallel. Returns True if more are still due."""
        if not self.twitch_auth.mode():
            return False
        with self.lock:
            names = [s["name"] for s in self.cfg["streamers"] if s["platform"] == "twitch"]
            now = time.time()
            due = [n for n in names if self.twitch.user_ids.get(n)
                   and (n not in self.schedules or now >= self.schedules[n]["next_fetch"])]
            # Never-fetched channels first (e.g. a fresh import), then the most overdue
            due.sort(key=lambda n: self.schedules[n]["next_fetch"] if n in self.schedules else 0)
        batch = due[:self.SCHEDULE_BATCH]
        if not batch:
            return False

        def fetch(n):
            try:
                # Spread the next fetch out so a big list doesn't all come due at the same moment again
                return n, {**self.twitch.schedule(self.twitch.user_ids[n]),
                           "next_fetch": time.time() + 1800 + random.uniform(0, 300)}
            except Exception:
                return n, None

        results = list(pool.map(fetch, batch))
        with self.lock:
            still_listed = {s["name"] for s in self.cfg["streamers"] if s["platform"] == "twitch"}
            for n, sch in results:
                if n not in still_listed:
                    self.schedules.pop(n, None)
                elif sch:
                    self.schedules[n] = sch
                else:
                    cached = self.schedules.get(n) or {"segments": [], "vacation": None}
                    self.schedules[n] = {**cached, "next_fetch": time.time() + 300}
        self.push_state()
        return len(due) > len(batch)

    def apply_results(self, results):
        to_notify, already_live = [], []
        with self.lock:
            notify = {(s["platform"], s["name"]): s["notify"] for s in self.cfg["streamers"]}
            for key, st in results.items():
                if key not in notify:
                    continue  # removed while checking
                prev = self.status.get(key, {})
                # On a temporary error keep the last known state, so it doesn't re-trigger "went live" alerts
                if st["state"] == "error" and prev.get("state") in ("live", "offline"):
                    st = {**prev, "stale": st.get("error")}
                # EventSub reported "live" but Helix doesn't list the stream yet: trust EventSub for a few minutes
                if st["state"] == "offline" and prev.get("pending_until", 0) > time.time():
                    st = prev
                if st["state"] in ("live", "offline") and not st.get("avatar") and prev.get("avatar"):
                    st["avatar"] = prev["avatar"]
                if st["state"] == "live" and prev.get("state") != "live" and notify[key]:
                    # Seen offline before: a real "went live". Otherwise this is the first known state (app start,
                    # newly added/imported, recovered from errors): they were already live, so no alert each.
                    if prev.get("state") == "offline":
                        to_notify.append((key, st))
                    else:
                        already_live.append((key, st))
                self.status[key] = st
            self.last_check = time.strftime("%H:%M:%S")
        for key, st in to_notify:
            self.notify(key, st)
        if len(already_live) == 1:
            self.notify(*already_live[0])
        elif already_live:
            self.notify_already_live(already_live)
        self.push_state()

    def notify(self, key, st):
        plat, name = key
        url = stream_url(plat, name)
        title = f"{st.get('display', name)} is live on {PLATFORM_LABEL[plat]}"
        msg = st.get("title", "").strip() or "Stream started"
        self.toast(title, [msg, st.get("game")], launch=url, actions=[("Watch", url)], tag=f"{plat}-{name}")
        card = {"id": f"{plat}-{name}", "name": st.get("display", name), "platform": PLATFORM_LABEL[plat],
                "plat": plat, "title": msg, "game": st.get("game") or "", "avatar": st.get("avatar") or "", "url": url}
        threading.Thread(target=self.maybe_popup, args=(card,), daemon=True).start()

    def notify_already_live(self, entries):
        """One toast for streamers that were already live when first checked, instead of one each."""
        names = [st.get("display") or name for (_, name), st in entries]
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        log(f"app: {len(names)} streamers already live at first check, one summary alert")
        self.toast(f"{len(names)} streamers are live", [shown], tag="already-live")

    def alert_style(self):
        style = self.cfg.get("alert_style")
        return style if style in ALERT_STYLES else "standard"

    def popup_mode(self):
        mode = self.cfg.get("popup")
        return mode if mode in POPUP_MODES else "auto"

    def popup_corner(self):
        corner = self.cfg.get("popup_corner")
        return corner if corner in POPUP_CORNERS else "top-right"

    def popup_seconds(self):
        try:
            seconds = int(self.cfg.get("popup_seconds", 8))
        except (TypeError, ValueError):
            seconds = 8
        return seconds if seconds in POPUP_SECONDS else 8

    def send_test_alert(self, delay=10, style=None, popup=None, corner=None, seconds=None):
        """Test toast (and pop-up, by the pop-up setting) after `delay` s, so the user can switch to a game
        first. The other arguments let Settings test choices before saving them; None uses the saved ones."""
        style = style if style in ALERT_STYLES else self.alert_style()
        corner = corner if corner in POPUP_CORNERS else self.popup_corner()
        try:
            seconds = int(seconds) if int(seconds) in POPUP_SECONDS else self.popup_seconds()
        except (TypeError, ValueError):
            seconds = self.popup_seconds()

        def later():
            time.sleep(max(0, min(int(delay), 60)))
            log(f"app: sending test alert ({style})")
            self.toast(f"Test alert ({style.capitalize()} style)",
                       ["This is how a \"went live\" alert looks.", "Streamer name and stream title appear here."],
                       tag="test", background=False, style=style)
            self.maybe_popup({"id": "test", "name": "Test alert", "platform": "Stream Notifier", "plat": "test",
                              "title": "This is how the in-game pop-up looks.",
                              "game": f"Click to close, or wait {seconds} seconds.", "avatar": "", "url": "",
                              "corner": corner, "seconds": seconds},
                             mode=popup)
        threading.Thread(target=later, daemon=True).start()

    def toast(self, title, lines, launch=None, actions=(), tag=None, background=True, style=None):
        """Show a Windows toast under our app ID. "important" style marks it urgent (always breaks through
        Do Not Disturb; Windows hides the content over full-screen apps until clicked). Falls back to a
        normal toast, then to winotify."""
        lines = [str(l)[:250] for l in lines if l]
        style = style if style in ALERT_STYLES else self.alert_style()
        important = style == "important"
        tag = tag or f"alert-{time.time():.0f}"

        def event(what):
            log(f"app: toast {tag}: {what}")

        def check_center():
            time.sleep(3)
            event({True: "in notification centre", False: "NOT in notification centre",
                   None: "notification centre unreadable"}[win_notify.in_notification_center(tag)])

        def build(urgent):
            return win_notify.toast_xml(title[:100], lines, launch=launch, actions=actions, icon=ICON_PNG,
                                        urgent=urgent)

        def dropped(code):  # Windows accepted the urgent toast but failed to show it: send a plain one
            log(f"app: urgent toast dropped by Windows ({code}), sending a normal one")
            try:
                win_notify.show_toast(build(False), tag)
            except Exception as e:
                log(f"app: normal toast failed: {e!r}")

        def show():
            event(f"sending, style {style}, app ID {win_notify.APP_ID}, "
                  f"Windows notification state: {win_notify.notification_state()}, "
                  f"app notifications: {win_notify.notifications_blocked() or 'on'}")
            for urgent in ((True, False) if important else (False,)):
                try:
                    win_notify.show_toast(build(urgent), tag, on_failed=dropped if urgent else None,
                                          on_event=event)
                    event(f"shown as {'urgent' if urgent else 'standard'} toast")
                    threading.Thread(target=check_center, daemon=True).start()
                    return
                except Exception as e:
                    log(f"app: {'urgent' if urgent else 'normal'} toast failed: {e!r}")
            try:  # last resort: the old PowerShell-based toasts
                from winotify import Notification, audio
                n = Notification(app_id=win_notify.APP_ID, title=title[:100], msg="\n".join(lines)[:250],
                                 icon=ICON_PNG, launch=launch or "")
                n.set_audio(audio.Default, loop=False)
                for label, url in actions:
                    n.add_actions(label=label, launch=url)
                n.show()
            except Exception as e:
                log(f"app: fallback toast failed: {e!r}")
        if background:
            threading.Thread(target=show, daemon=True).start()
        else:
            show()

    def open_notification_settings(self):
        os.startfile("ms-settings:notifications")

    # ----- in-game pop-up
    def maybe_popup(self, alert, mode=None):
        mode = mode if mode in POPUP_MODES else self.popup_mode()
        code = win_notify.notification_state_code()
        wanted = popup_wanted(mode, code)
        log(f"app: pop-up {alert['id']}: {'shown' if wanted else 'not shown'} "
            f"(mode {mode}, Windows: {win_notify.notification_state(code)})")
        if wanted:
            self.show_popup(alert)

    def show_popup(self, alert):
        with self.popup_lock:
            self.popup_alerts = [a for a in self.popup_alerts if a["id"] != alert["id"]]
            # "at" changes the card's content, so the page restarts its countdown bar for a repeated alert
            alert = {"corner": self.popup_corner(), "seconds": self.popup_seconds(), **alert}
            self.popup_alerts.append({**alert, "at": time.time(), "until": time.time() + alert["seconds"]})
            self.popup_alerts = self.popup_alerts[-POPUP_MAX:]
            first = not self.popup_visible
            self.popup_visible = True
        self.render_popup()
        if first:
            threading.Thread(target=self._popup_timer, daemon=True).start()

    def render_popup(self):
        with self.popup_lock:
            alerts = [{k: v for k, v in a.items() if k != "until"} for a in self.popup_alerts]
        if not alerts:
            self.hide_popup()
            return
        corner = alerts[-1]["corner"]  # the newest alert's: a Settings test can try a corner before saving
        self._eval(self.popup, f"window.setAlerts && setAlerts({json.dumps(alerts)}, {json.dumps(corner)})")
        # measured before showing, while the game is still the foreground window
        x, y, w, h = popup_rect(*foreground_monitor(), len(alerts), corner)
        if not self.popup_shown_once:
            self.prepare_popup()
            self.popup.show()  # focus=False: pywebview shows it without activation
            self.popup_shown_once = True
        hwnd = find_hwnd(POPUP_TITLE)
        if hwnd:
            user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW)

    def prepare_popup(self):
        hwnd = find_hwnd(POPUP_TITLE)
        if hwnd:
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                  (style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST) & ~WS_EX_APPWINDOW)
            dwm_set(hwnd, 33, 2)  # rounded corners
        return hwnd

    def _popup_timer(self):
        while self.popup_visible and not self.quitting:
            time.sleep(0.25)
            with self.popup_lock:
                before = len(self.popup_alerts)
                self.popup_alerts = [a for a in self.popup_alerts if a["until"] > time.time()]
                changed = len(self.popup_alerts) != before
            if changed:
                self.render_popup()

    def hide_popup(self):
        with self.popup_lock:
            self.popup_alerts = []
            self.popup_visible = False
        hwnd = find_hwnd(POPUP_TITLE)
        if hwnd:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE

    def popup_close(self, alert_id):
        with self.popup_lock:
            self.popup_alerts = [a for a in self.popup_alerts if a["id"] != alert_id]
        self.render_popup()

    def popup_open(self, alert_id):
        with self.popup_lock:
            url = next((a["url"] for a in self.popup_alerts if a["id"] == alert_id), "")
        if url:
            webbrowser.open(url)
        self.popup_close(alert_id)

    # ----- tray
    def update_tray(self):
        if not self.tray:
            return
        with self.lock:
            live = sum(1 for s in self.status.values() if s.get("state") == "live")
        try:
            self.tray.icon = make_icon(live=live > 0)
            self.tray.title = f"{APP} - {live} live" if live else f"{APP} - nobody live"
        except Exception:
            pass

    def run_tray(self):
        self.tray = pystray.Icon(APP, make_icon(), APP, menu=pystray.Menu(
            pystray.MenuItem("Quick view", lambda: self.toggle_flyout(), default=True, visible=False),
            pystray.MenuItem("Open Stream Notifier", lambda: self.show_main()),
            pystray.MenuItem("Refresh now", lambda: self.wake.set()),
            pystray.MenuItem("Reset quick view position", lambda: self.reset_flyout_position()),
            pystray.MenuItem("Send test alert in 10 s", pystray.Menu(
                pystray.MenuItem("Standard", lambda: self.send_test_alert(10, "standard")),
                pystray.MenuItem("Important", lambda: self.send_test_alert(10, "important")),
            )),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"Version {VERSION}", None, enabled=False),
            pystray.MenuItem("Quit", lambda: self.quit()),
        ))
        self.update_tray()
        self.tray.run()

    # ----- flyout (tray quick view)
    def set_flyout_size(self, width, height):
        self.flyout_css = (max(260, int(width)), max(120, min(int(height), 900)))
        if self.flyout_visible:
            self.position_flyout()

    def position_flyout(self):
        hwnd = find_hwnd(FLYOUT_TITLE)
        if not hwnd:
            return None
        scale = window_scale(hwnd)
        w, h = int(self.flyout_css[0] * scale), int(self.flyout_css[1] * scale)
        pos = self.cfg["flyout"].get("pos")
        if pos:  # where the user dragged it, kept fully on that monitor's screen
            wa = monitor_work_area(pos[0] + w // 2, pos[1] + 20)
            x = max(wa.left, min(int(pos[0]), wa.right - w))
            y = max(wa.top, min(int(pos[1]), wa.bottom - h))
        else:    # default: next to the tray, on the main screen
            wa = work_area()
            m = int(12 * scale)
            x = wa.left + m if wa.left > 0 else wa.right - w - m   # taskbar on the left?
            y = wa.top + m if wa.top > 0 else wa.bottom - h - m    # taskbar at the top?
        after = HWND_TOPMOST if self.cfg["flyout"].get("pinned") else HWND_NOTOPMOST
        user32.SetWindowPos(hwnd, after, x, y, w, h, SWP_SHOWWINDOW if self.flyout_visible else SWP_NOACTIVATE)
        self.flyout_xy = (x, y)
        return hwnd

    def remember_flyout_pos(self, hwnd):
        """If the user dragged the quick view somewhere else, save that spot."""
        if not hwnd or self.flyout_xy is None or user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000:
            return  # still dragging
        r = window_rect(hwnd)
        if (r.left, r.top) != self.flyout_xy and r.right > r.left:
            self.flyout_xy = (r.left, r.top)
            with self.lock:
                self.cfg["flyout"]["pos"] = [r.left, r.top]
                save_config(self.cfg)

    def reset_flyout_position(self):
        with self.lock:
            self.cfg["flyout"]["pos"] = None
            save_config(self.cfg)
        if self.flyout_visible:
            self.position_flyout()
        else:
            self.show_flyout()  # show where it is now, so the reset is visible

    def set_flyout_pinned(self, pinned):
        with self.lock:
            self.cfg["flyout"]["pinned"] = pinned
            save_config(self.cfg)
        hwnd = find_hwnd(FLYOUT_TITLE)
        if hwnd:
            user32.SetWindowPos(hwnd, HWND_TOPMOST if pinned else HWND_NOTOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        self.push_state()

    def dismiss_flyout(self):
        """Close the quick view after an action, unless it's pinned."""
        if not self.cfg["flyout"].get("pinned"):
            self.hide_flyout()

    def prepare_flyout(self):
        hwnd = find_hwnd(FLYOUT_TITLE)
        if hwnd:
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
            dwm_set(hwnd, 33, 2)  # DWMWA_WINDOW_CORNER_PREFERENCE = round
        return hwnd

    def toggle_flyout(self):
        if self.flyout_visible:
            self.hide_flyout()
        elif time.time() - self.flyout_hidden_at > 0.4:  # click on tray icon that just closed it
            self.show_flyout()

    def show_flyout(self):
        self.prepare_flyout()
        self.flyout_visible = True
        self.position_flyout()
        self.flyout.show()
        hwnd = self.position_flyout()
        if hwnd:
            user32.SetForegroundWindow(hwnd)
        self.push_state()
        threading.Thread(target=self._watch_flyout_focus, daemon=True).start()

    def _watch_flyout_focus(self):
        """Remember drags, and close the quick view when the user clicks anywhere else (unless pinned)."""
        time.sleep(0.35)
        hwnd = find_hwnd(FLYOUT_TITLE)
        while self.flyout_visible and not self.quitting:
            self.remember_flyout_pos(hwnd)
            if not self.cfg["flyout"].get("pinned") and user32.GetForegroundWindow() != hwnd:
                self.hide_flyout()
                return
            time.sleep(0.1)

    def hide_flyout(self):
        if not self.flyout_visible:
            return
        self.remember_flyout_pos(find_hwnd(FLYOUT_TITLE))
        self.flyout_visible = False
        self.flyout_hidden_at = time.time()
        try:
            self.flyout.hide()
        except Exception:
            pass

    # ----- main window
    def show_main(self, page=""):
        self.dismiss_flyout()
        self.main.show()
        hwnd = find_hwnd(APP)
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
        if page == "settings":
            threading.Thread(target=self._eval, args=(self.main, "window.openSettings && openSettings()"),
                             daemon=True).start()
        elif page == "add":
            threading.Thread(target=self._eval, args=(self.main, "window.openAdd && openAdd()"),
                             daemon=True).start()

    def on_main_closing(self):
        if self.quitting:
            return True
        threading.Thread(target=self.main.hide, daemon=True).start()
        return False  # keep running in the tray

    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.wake.set()
        self.schedule_wake.set()
        try:
            self.tray.stop()
        except Exception:
            pass
        for w in (self.popup, self.flyout, self.main):
            try:
                w.destroy()
            except Exception:
                pass

    def on_start(self):
        threading.Thread(target=self.poll_loop, daemon=True).start()
        threading.Thread(target=self.schedule_loop, daemon=True).start()
        threading.Thread(target=self.run_tray, daemon=True).start()
        self.eventsub.start()
        self.flyout.events.loaded += lambda: self.prepare_flyout()
        self.popup.events.loaded += lambda: self.prepare_popup()

    def run(self):
        webview.start(self.on_start, gui="edgechromium", icon=ICON_ICO, private_mode=False,
                      storage_path=os.path.join(DATA_DIR, "webview"))


def already_running():
    """Single-instance guard: if the app is already running, bring its window up instead."""
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\StreamNotifierSingleInstance")
    if ctypes.windll.kernel32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return False
    hwnd = find_hwnd(APP)
    if hwnd:
        user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
    return True


if __name__ == "__main__":
    try:
        win_notify.set_process_app_id()  # before any window: taskbar, shortcuts and toasts share one identity
    except Exception:
        pass
    if not already_running():
        App(start_hidden="--hidden" in sys.argv).run()
