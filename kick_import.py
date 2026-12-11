"""Read Kick channel names from screenshots of the user's follow list.

Kick's public API has no "channels I follow" endpoint, so the import reads the names off a screenshot
with the OCR engine built into Windows (Windows.Media.Ocr: offline, nothing to download) and the app
then checks every name against the Kick API before offering it.

Everything except `ocr_lines()` is plain Python, so the filtering can be tested on any OS.
"""

import re

# Lines are dicts: {"text": str, "x": float, "y": float, "w": float, "h": float} (pixels, top-left origin)

NAME_RE = re.compile(r"[A-Za-z0-9_]{3,25}")  # Kick usernames: letters, digits, underscore

# Headings after which the list is no longer "channels you follow". Everything below one of these and
# at or right of its left edge is ignored (sidebar "Recommended", the "Channels you might like" row,
# and the "Show More / Show Less" button that ends the sidebar's Following list).
STOP_HEADINGS = {"recommended", "recommendedchannels", "channelsyoumightlike", "youmightlike",
                 "showmore", "showless", "suggested", "suggestedchannels"}

# Single words that appear on Kick pages but are never followed channels: navigation, tabs, buttons,
# stream tags. A real channel with one of these names can still be added by typing it.
UI_WORDS = {
    "following", "home", "browse", "events", "drops", "search", "live", "offline", "channels", "channel",
    "categories", "category", "clips", "videos", "about", "chat", "follow", "unfollow", "subscribe",
    "login", "signup", "upcoming", "streams", "recommended", "viewers", "followers", "more", "less",
    "show", "kick", "new", "vod", "vods", "rerun", "hosting", "watching", "settings", "notifications",
    "inbox", "dashboard", "creator", "explore", "for", "you", "top", "trending",
    # language / content tags shown as pills on stream cards
    "english", "czech", "slovak", "german", "spanish", "french", "polish", "portuguese", "russian",
    "italian", "turkish", "arabic", "dutch", "swedish", "norwegian", "danish", "finnish", "hungarian",
    "romanian", "ukrainian", "japanese", "korean", "chinese", "vietnamese", "thai", "indonesian",
    "filipino", "hindi", "greek", "bulgarian", "croatian", "serbian", "other",
}

_TRIM = " \t·•●○◦.,:;!?|()[]{}<>\"'`~*#…"


def _clean(text):
    return text.strip().strip(_TRIM).lstrip("@")


def _key(text):
    return re.sub(r"[^a-z]", "", text.lower())


def extract_names(lines):
    """Pick the follow-list channel names out of OCR lines. Returns names in reading order, deduplicated
    case-insensitively, with the spelling OCR produced (matching against Kick happens later)."""
    lines = [dict(l, text=str(l.get("text", ""))) for l in lines if str(l.get("text", "")).strip()]
    if not lines:
        return []
    lines.sort(key=lambda l: (l["y"], l["x"]))

    # Only look below the first "Following" heading when there is one (skips the top navigation bar).
    tops = [l["y"] + l["h"] for l in lines if _key(l["text"]) == "following"]
    top = min(tops) if tops else float("-inf")

    stops = [l for l in lines if _key(l["text"]) in STOP_HEADINGS]

    def below_stop(l):
        return any(l["y"] > s["y"] + s["h"] / 2 and l["x"] >= s["x"] - 12 for s in stops)

    def is_subtitle(l):
        # Kick lists a channel's category ("Just Chatting", a game) in smaller text right under the name.
        for a in lines:
            if a is l:
                continue
            dy = l["y"] - a["y"]
            hh = max(a["h"], l["h"])
            if 0 < dy <= 1.5 * hh and abs(a["x"] - l["x"]) <= max(10, 0.8 * hh):
                return True
        return False

    def beside_other_text(l):
        # Tag pills on stream cards ("Just Chatting  Czech  18+") sit on one row after a wider word.
        # A tiny word right before the name (e.g. letters in an avatar) is skipped instead.
        for a in lines:
            if a is l:
                continue
            same_row = abs((a["y"] + a["h"] / 2) - (l["y"] + l["h"] / 2)) < max(a["h"], l["h"]) / 2
            gap = l["x"] - (a["x"] + a["w"])
            if same_row and -2 <= gap <= 2.5 * max(a["h"], l["h"]) and a["w"] >= 2 * a["h"]:
                return True
        return False

    def is_icon_text(l):
        # Short text immediately left of another word on the same row: avatar letters like "L2M".
        if l["w"] >= 2 * l["h"]:
            return False
        for b in lines:
            if b is l:
                continue
            same_row = abs((b["y"] + b["h"] / 2) - (l["y"] + l["h"] / 2)) < max(b["h"], l["h"]) / 2
            gap = b["x"] - (l["x"] + l["w"])
            if same_row and 0 <= gap <= 2 * max(b["h"], l["h"]):
                return True
        return False

    names, seen = [], set()
    for l in lines:
        name = _clean(l["text"])
        if not NAME_RE.fullmatch(name) or not re.search(r"[A-Za-z]", name):
            continue
        if name.lower() in UI_WORDS or _key(name) in STOP_HEADINGS or l["y"] < top or below_stop(l):
            continue
        if is_subtitle(l) or beside_other_text(l) or is_icon_text(l):
            continue
        if name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def parse_typed_names(text):
    """Names typed or pasted by the user: one per line (or separated by commas/spaces); kick.com links work."""
    out, seen = [], set()
    for tok in re.split(r"[\s,;]+", text or ""):
        m = re.search(r"kick\.com/(?:popout/)?([A-Za-z0-9_\-]+)", tok, re.I)
        name = (m.group(1) if m else tok).strip().strip(_TRIM).lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_\-]{2,30}", name) and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


# Characters OCR commonly mixes up in UI fonts.
_CONFUSIONS = [("l", "i"), ("i", "l"), ("l", "1"), ("1", "l"), ("i", "1"), ("o", "0"), ("0", "o"),
               ("rn", "m"), ("m", "rn"), ("vv", "w"), ("5", "s"), ("s", "5"), ("8", "b")]


def slug_variants(name):
    """Kick slugs to try for a name, best first. Kick slugs are lower case and may use '-' for '_'."""
    n = name.lower()
    out = [n]
    if "_" in n:
        out.append(n.replace("_", "-"))
    if "-" in n:
        out.append(n.replace("-", "_"))
    return out


def ocr_fix_variants(name, limit=8):
    """Extra spellings for a name Kick didn't find, undoing one typical OCR mix-up at a time."""
    n = name.lower()
    out = []
    for a, b in _CONFUSIONS:
        start = 0
        while True:
            i = n.find(a, start)
            if i < 0:
                break
            v = n[:i] + b + n[i + len(a):]
            if v != n and v not in out:
                out.append(v)
            start = i + 1
    return out[:limit]


# ---------------------------------------------------------------- Windows OCR

def prepare_image(img, max_dim=10000):
    """Grayscale, dark-on-light (Kick is a dark site) and upscaled so small sidebar text reads well."""
    from PIL import ImageOps, ImageStat
    g = img.convert("L")
    if ImageStat.Stat(g).mean[0] < 128:
        g = ImageOps.invert(g)
    scale = 1
    while scale < 3 and g.height * (scale + 1) <= 2400 and max(g.size) * (scale + 1) <= max_dim:
        scale += 1
    if max(g.size) > max_dim:  # very large image: shrink to the engine's limit
        f = max_dim / max(g.size)
        g = g.resize((max(1, int(g.width * f)), max(1, int(g.height * f))))
        return g, f
    if scale > 1:
        g = g.resize((g.width * scale, g.height * scale))
    return g, scale


def _pick_engine():
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine
    # English reads usernames without "correcting" them to accented words; fall back to whatever is installed.
    for tag in ("en-US", "en-GB", "en"):
        lang = Language(tag)
        if OcrEngine.is_language_supported(lang):
            eng = OcrEngine.try_create_from_language(lang)
            if eng:
                return eng
    eng = OcrEngine.try_create_from_user_profile_languages()
    if eng:
        return eng
    for lang in OcrEngine.available_recognizer_languages:
        eng = OcrEngine.try_create_from_language(lang)
        if eng:
            return eng
    return None


class OcrUnavailable(Exception):
    pass


def ocr_lines(img):
    """Run Windows OCR on a PIL image. Returns lines in the original image's pixel coordinates."""
    import asyncio
    try:
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
    except ImportError as e:
        raise OcrUnavailable("Text recognition isn't available on this PC.") from e

    engine = _pick_engine()
    if engine is None:
        raise OcrUnavailable("Windows has no text-recognition language installed. "
                             "Add English in Settings > Time & language > Language & region, "
                             "or type the names instead.")
    g, scale = prepare_image(img, int(OcrEngine.max_image_dimension or 10000))
    bitmap = SoftwareBitmap.create_copy_from_buffer(g.tobytes(), BitmapPixelFormat.GRAY8, g.width, g.height)

    async def run():
        return await engine.recognize_async(bitmap)

    result = asyncio.run(run())
    words = [[(w.text, w.bounding_rect.x, w.bounding_rect.y, w.bounding_rect.width, w.bounding_rect.height)
              for w in line.words] for line in result.lines]
    return [{**seg, "x": seg["x"] / scale, "y": seg["y"] / scale, "w": seg["w"] / scale, "h": seg["h"] / scale}
            for seg in split_lines(words)]


def split_lines(lines_of_words):
    """Windows OCR can put text from one row into a single line even when it's far apart
    ("GodwinCZ ........ 106"). Split each line where the gap between words is wider than a space."""
    out = []
    for words in lines_of_words:
        seg = []
        for wd in sorted(words, key=lambda w: w[1]):
            if seg:
                prev = seg[-1]
                gap = wd[1] - (prev[1] + prev[3])
                if gap > 1.2 * max(prev[4], wd[4]):
                    out.append(_merge(seg))
                    seg = []
            seg.append(wd)
        if seg:
            out.append(_merge(seg))
    return out


def _merge(words):
    x0 = min(w[1] for w in words)
    y0 = min(w[2] for w in words)
    x1 = max(w[1] + w[3] for w in words)
    y1 = max(w[2] + w[4] for w in words)
    return {"text": " ".join(w[0] for w in words), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}
