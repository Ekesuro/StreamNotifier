# Stream Notifier

A small Windows tray app that notifies you when your favorite **Twitch** and **Kick** streamers go live.

- Card view of live streamers with preview image, title, game, viewers and uptime
- Windows notification when someone goes live, with a **Watch** button (instant for Twitch)
- Turn notifications on or off per streamer
- Alerts can get through Windows' Do Not Disturb while you play (see below)
- Shows the next scheduled stream (or a break) for Twitch streamers who use the Twitch schedule
- Quick view: left-click the tray icon to see who is live at a glance; drag it anywhere, or pin it on top
- Light, dark, or follow Windows theme
- Optional start with Windows (runs quietly in the tray)

## Download

Get `StreamNotifier.exe` from the [Releases](../../releases) page and run it. No installation or Python needed.

Requirements: Windows 10 or 11 with the Microsoft Edge WebView2 Runtime (already included in Windows 11 and most up-to-date Windows 10 PCs).

> The exe is not code-signed, so Windows SmartScreen may show "Windows protected your PC" the first time. Click **More info → Run anyway**.

## Setup

**Twitch:** open **Settings** and click **Sign in with Twitch**. Your browser opens twitch.tv/activate; check that the code matches the one in the app and click **Authorize**. That's it, no API keys needed. The app only reads who is live; it never posts or changes anything on your account. Being signed in also enables instant go-live alerts (Twitch EventSub).

<details>
<summary>Prefer your own Twitch API keys instead?</summary>

Open **Advanced** under Twitch in Settings, then:
1. Go to https://dev.twitch.tv/console/apps and click **Register Your Application**.
2. Name: anything. OAuth Redirect URL: `http://localhost`. Category: *Application Integration*.
3. Copy the **Client ID**, click **New Secret** and copy the **Client Secret**.

With keys, alerts come from regular checks (every minute by default) instead of instantly.
</details>

**Kick** (only needed if you follow Kick streamers). Kick needs your own free app keys, entered in **Settings**:
1. Go to https://kick.com/settings/developer and click **Create App**.
2. Name: letters and numbers only. Redirect URL: `http://localhost`. No extra scopes needed.
3. Copy the **Client ID** and **Client Secret**.

**Import follows.** *Add streamer → import the channels you follow* picks streamers from your follow list:
- **Twitch:** read straight from your account (asks once for read-only permission).
- **Kick:** Kick doesn't let apps read follows, so take a screenshot of your Following list on kick.com
  (Win+Shift+S, then Ctrl+V in the import window) or type the names. The text is read by Windows' built-in
  text recognition, on your PC; the picture is never saved or sent anywhere. Every name is checked on Kick
  before you add it, so this needs your Kick keys.

**Alerts during games (Windows 11).** Windows turns on Do Not Disturb while you play or use an app in full
screen. **Settings → Alerts during games → Alert style**:
- **Standard** (default): full alert with streamer and title. During Do Not Disturb it only pops up
  if Stream Notifier is on Windows' priority list: click **Open Windows notification settings**, then
  **Set priority notifications → Add apps → Stream Notifier**. Over a full-screen app or game (borderless
  included) Windows shows no banner at all, even for priority apps; the alert waits in the notification centre.
- **Important**: always breaks through Do Not Disturb, but over full-screen apps Windows only shows
  "New important notification" with a **View notification** button (a Windows 11 privacy rule).

- **In-game pop-up** (default: *When Windows hides alerts*): Stream Notifier's own alert in a corner of the
  game's screen (top right by default; any corner) for 5, 8 or 12 seconds, without taking focus from the game.
  Click it to open the stream. It can't
  appear over games in exclusive full screen; use borderless mode for those.

**Send test alert in 10 s** gives you time to switch to a game and check. The app adds a Start menu shortcut
so Windows lists it on the priority list.

Your sign-in, keys and streamer list are stored locally in `%APPDATA%\StreamNotifier\config.json`.
If something goes wrong, `%APPDATA%\StreamNotifier\log.txt` records sign-in and instant-alert events (never tokens).

## Running from source

```bash
pip install -r requirements.txt
python stream_notifier.py
```

## Building the exe

```bash
pip install -r requirements.txt pyinstaller
python build.py
```

The result is `dist/StreamNotifier.exe`.

GitHub Actions also builds the exe on a Windows runner for every push to `main`, every pull request and on demand (Actions → Build Windows EXE → Run workflow). Download it from the run's Artifacts section. When a release is published, the workflow attaches the exe and its SHA-256 checksum to it.

To release: set the version in `version.py` (it goes into the exe's file properties, the tray menu and `log.txt`), merge, then publish a GitHub release whose tag matches it exactly (for example `1.2.0`). The build fails if the tag and `version.py` differ.

## Built with

[pywebview](https://pywebview.flowrl.com/) · [pystray](https://github.com/moses-palmer/pystray) · [PyWinRT](https://github.com/pywinrt/pywinrt) · [winotify](https://github.com/versa-syahptr/winotify) · [websocket-client](https://github.com/websocket-client/websocket-client) · [Pillow](https://python-pillow.org/)

Developed with help from [Claude](https://claude.com/claude-code) by Anthropic.
