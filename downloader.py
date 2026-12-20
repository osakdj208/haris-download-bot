#!/usr/bin/env python3
"""
📥 محرك بوت هاريس للتنزيل — وحدة التنزيل المعزولة.

Standalone public-media download engine (inspired by the feature set
of Borodutch/VideoDownloadBot, MIT, but written from scratch on top of
the proven patterns of the CyberSecAgent media factory v12.103).

Binding rules, pinned by tests:
- PUBLIC links only, from a strict host allowlist. Any other host —
  and any IP-literal, credentialed, or non-standard-port URL — is
  refused before any network call (SSRF guard). yt-dlp itself is
  restricted to the allowlisted platforms' extractors; the generic
  extractor and playlist/channel/user extractors never run.
- No login, no cookies, no passwords, no private accounts, no DRM
  bypass — ever. There is no cookie option anywhere in this codebase.
  When a platform demands sign-in, the user gets an honest Arabic
  explanation, not a workaround.
- Albums/carousels: every video (up to 10) is fetched and sent as one
  Telegram album. Long lists (channels/playlists) are refused honestly.
- Parallel fair queue (default 3 workers), per-user fairness, cancel
  support, progress reporting, Telegram flood (429) retry honoring
  retry_after.
- Send ceiling 49MB (Telegram Bot API upload limit is 50MB): an
  oversize choice is never sent; the user is offered a lower quality
  or smart compression to 25/49MB instead.
- Duration cap 60 minutes, practical job timeout 10 minutes, live
  streams refused with an honest message.
- Kill switch: DOWNLOAD_ENABLED=0 disables downloading.
- yt_dlp is imported lazily: importing this module never fails just
  because the dependency is missing.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid

# ---------------------------------------------------------------- limits
MAX_SEND_MB = float(os.environ.get("DOWNLOAD_MAX_MB", "49"))
MAX_SEND_BYTES = int(MAX_SEND_MB * 1024 * 1024)
MAX_DURATION_S = int(os.environ.get("DOWNLOAD_MAX_DURATION", "3600"))
# Source ceiling for the compress path (download bigger, shrink to fit).
MAX_SOURCE_BYTES = int(os.environ.get("DOWNLOAD_MAX_SOURCE_MB", "250")) * 1024 * 1024
JOB_TIMEOUT_S = int(os.environ.get("DOWNLOAD_TIMEOUT", "600"))
MAX_PARALLEL = max(1, int(os.environ.get("DOWNLOAD_PARALLEL", "3")))
QUEUE_MAX = int(os.environ.get("DOWNLOAD_QUEUE_MAX", "30"))
PER_USER_MAX = int(os.environ.get("DOWNLOAD_PER_USER_MAX", "3"))
ALBUM_MAX = 10


def enabled():
    """Kill switch: DOWNLOAD_ENABLED=0/false/no/off disables downloads."""
    return os.environ.get("DOWNLOAD_ENABLED", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def engine_available():
    """(ok, detail) — is yt-dlp importable and ffmpeg present?"""
    try:
        import yt_dlp  # noqa: F401
    except Exception as exc:
        return False, f"yt-dlp غير متاح ({type(exc).__name__})"
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg غير متاح"
    return True, "ok"


# ---------------------------------------------------------------- allowlist
# platform -> (Arabic label, allowed host suffixes). A host matches when
# it equals a suffix or ends with "." + suffix.
PLATFORMS = {
    "youtube": ("يوتيوب", ("youtube.com", "youtu.be",
                           "youtube-nocookie.com")),
    "tiktok": ("تيك توك", ("tiktok.com",)),
    "instagram": ("إنستغرام", ("instagram.com",)),
    "facebook": ("فيسبوك", ("facebook.com", "fb.watch", "fb.com")),
    "x": ("X (تويتر)", ("x.com", "twitter.com")),
    "vimeo": ("Vimeo", ("vimeo.com",)),
    "dailymotion": ("Dailymotion", ("dailymotion.com", "dai.ly")),
    "soundcloud": ("SoundCloud", ("soundcloud.com",)),
    "twitch": ("Twitch", ("twitch.tv",)),
    "reddit": ("Reddit", ("reddit.com", "redd.it")),
}

PLATFORM_LIST_AR = "يوتيوب، تيك توك، إنستغرام، فيسبوك، X، Vimeo، " \
                   "Dailymotion، SoundCloud، Twitch (مقاطع)، Reddit"

# yt-dlp extractor allowlist (regexes, fullmatch, case-insensitive):
# single-post extractors of the allowlisted platforms only — never the
# generic extractor, never playlist/channel/user/search extractors.
ALLOWED_EXTRACTORS = [
    "youtube", "youtubeytbe", r"youtube:clip",
    "tiktok", r"vm\.tiktok",
    "instagram", "instagram:story",
    "facebook", "facebook:reel",
    "twitter",
    "vimeo",
    "dailymotion",
    "soundcloud",
    r"twitch:clips", r"twitch:videos:clips",
    "reddit",
    "end",
]

_URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"'«»]+", re.I)


def extract_first_url(text):
    """First http(s) URL in free text, trailing punctuation trimmed."""
    m = _URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?؟،؛)]}")


class LinkRefused(ValueError):
    """User-facing refusal with an Arabic, honest reason."""


class JobCancelled(Exception):
    """The user pressed cancel; not an error to report loudly."""


def validate_url(raw):
    """Validate + classify a user link.

    Returns {"url", "platform", "platform_ar", "host"} or raises
    LinkRefused with the exact Arabic reason shown to the user.
    No network access happens here."""
    url = extract_first_url(raw) or (raw or "").strip()
    if not url:
        raise LinkRefused(f"أرسل رابطًا عامًا من: {PLATFORM_LIST_AR}.")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urllib.parse.urlparse(url)
    except Exception:
        raise LinkRefused("الرابط غير مفهوم — انسخه كاملًا من التطبيق "
                          "وأعد إرساله.")
    if parts.scheme not in ("http", "https"):
        raise LinkRefused("أقبل روابط http/https فقط.")
    if parts.username or parts.password:
        raise LinkRefused("رابط يحمل بيانات دخول مدمجة — مرفوض. أرسل "
                          "رابط المنشور العام نفسه.")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise LinkRefused("الرابط بلا مضيف واضح — انسخه كاملًا وأعد "
                          "إرساله.")
    # IP literals (v4/v6) are never a platform: SSRF guard.
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host) or ":" in host:
        raise LinkRefused("روابط العناوين الرقمية مرفوضة — أرسل رابط "
                          "المنصة نفسه.")
    try:
        port = parts.port
    except ValueError:
        raise LinkRefused("منفذ الرابط غير صالح.")
    if port not in (None, 80, 443):
        raise LinkRefused("روابط المنافذ غير القياسية مرفوضة.")
    for platform, (label, suffixes) in PLATFORMS.items():
        for suffix in suffixes:
            if host == suffix or host.endswith("." + suffix):
                clean = urllib.parse.urlunparse(
                    ("https", host, parts.path or "/",
                     "", parts.query, ""))
                link = {"url": clean, "platform": platform,
                        "platform_ar": label, "host": host}
                link.update(classify_link(clean, platform, host))
                return link
    raise LinkRefused(
        f"المضيف «{host}» خارج المنصات المدعومة. أدعم الروابط العامة "
        f"من: {PLATFORM_LIST_AR} — فقط.")


_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _clean_username(raw):
    name = urllib.parse.unquote(raw or "").lstrip("@").strip("/")
    return name if _USERNAME_RE.match(name) else None


def classify_link(url, platform, host=""):
    """Detect content kind + account from the URL itself (no network).

    Returns {kind, kind_ar, username, account_url}. kind is one of
    story/highlight/reel/post/album/video/audio/profile/playlist/live/
    clip/track/other. username/account_url are None when the URL does
    not carry them — never invented."""
    parts = urllib.parse.urlparse(url)
    segs = [urllib.parse.unquote(x) for x in parts.path.split("/") if x]
    low = [x.lower() for x in segs]
    kind, kind_ar, username, account_url = "other", "محتوى", None, None

    def set_user(name, base):
        nonlocal username, account_url
        username = _clean_username(name)
        if username:
            account_url = base.format(u=username)

    if platform == "instagram":
        if low[:1] == ["stories"]:
            if low[1:2] == ["highlights"]:
                kind, kind_ar = "highlight", "هايلايت"
            else:
                kind, kind_ar = "story", "ستوري"
                if len(segs) > 1:
                    set_user(segs[1], "https://www.instagram.com/{u}/")
        elif low[:1] in (["reel"], ["reels"]):
            kind, kind_ar = "reel", "ريلز"
        elif low[:1] == ["p"]:
            kind, kind_ar = "post", "منشور"
        elif low[:1] == ["tv"]:
            kind, kind_ar = "video", "فيديو"
        elif segs and low[0] not in ("explore", "accounts", "direct",
                                     "about", "developer"):
            kind, kind_ar = "profile", "حساب"
            set_user(segs[0], "https://www.instagram.com/{u}/")
    elif platform == "tiktok":
        if segs and segs[0].startswith("@"):
            set_user(segs[0], "https://www.tiktok.com/@{u}")
            if low[1:2] == ["video"]:
                kind, kind_ar = "video", "فيديو"
            elif low[1:2] == ["photo"]:
                kind, kind_ar = "album", "ألبوم صور"
            else:
                kind, kind_ar = "profile", "حساب"
        else:
            kind, kind_ar = "video", "فيديو"
    elif platform == "youtube":
        if host == "youtu.be" or low[:1] == ["watch"] or \
                low[:1] == ["clip"]:
            kind, kind_ar = "video", "فيديو"
        elif low[:1] == ["shorts"]:
            kind, kind_ar = "reel", "شورتس"
        elif low[:1] == ["live"]:
            kind, kind_ar = "live", "بث مباشر"
        elif low[:1] == ["playlist"]:
            kind, kind_ar = "playlist", "قائمة تشغيل"
        elif segs and segs[0].startswith("@"):
            kind, kind_ar = "profile", "قناة"
            set_user(segs[0], "https://www.youtube.com/@{u}")
        elif low[:1] in (["channel"], ["c"], ["user"]):
            kind, kind_ar = "profile", "قناة"
            if len(segs) > 1 and low[0] != "channel":
                set_user(segs[1], "https://www.youtube.com/@{u}")
    elif platform == "x":
        if len(segs) >= 3 and low[1] == "status":
            kind, kind_ar = "post", "منشور"
            set_user(segs[0], "https://x.com/{u}")
        elif segs and low[0] not in ("home", "explore", "search",
                                     "notifications", "messages",
                                     "i", "settings", "compose"):
            kind, kind_ar = "profile", "حساب"
            set_user(segs[0], "https://x.com/{u}")
    elif platform == "facebook":
        if low[:1] in (["reel"], ["reels"]):
            kind, kind_ar = "reel", "ريلز"
        elif low[:1] in (["watch"], ["videos"], ["video.php"]) or \
                "videos" in low or host == "fb.watch":
            kind, kind_ar = "video", "فيديو"
        elif low[:1] in (["photo"], ["photos"], ["story.php"],
                         ["permalink.php"]):
            kind, kind_ar = "post", "منشور"
        elif segs and low[0] not in ("groups", "events", "marketplace",
                                     "gaming", "watch", "login"):
            kind, kind_ar = "profile", "صفحة/حساب"
            set_user(segs[0], "https://www.facebook.com/{u}")
            if "videos" in low:
                kind, kind_ar = "video", "فيديو"
    elif platform == "vimeo":
        kind, kind_ar = "video", "فيديو"
    elif platform == "dailymotion":
        kind, kind_ar = "video", "فيديو"
    elif platform == "soundcloud":
        if segs and low[0] not in ("discover", "upload", "you",
                                   "search", "settings", "pages",
                                   "people", "stream"):
            set_user(segs[0], "https://soundcloud.com/{u}")
            if low[1:2] == ["sets"]:
                kind, kind_ar = "album", "ألبوم صوتي"
            elif len(segs) > 1:
                kind, kind_ar = "audio", "صوت"
            else:
                kind, kind_ar = "profile", "حساب"
    elif platform == "twitch":
        if host.startswith("clips.") or "clip" in low:
            kind, kind_ar = "clip", "مقطع"
            if segs and not host.startswith("clips."):
                set_user(segs[0], "https://www.twitch.tv/{u}")
        elif low[:1] == ["videos"]:
            kind, kind_ar = "video", "فيديو"
        elif segs and low[0] not in ("directory", "settings",
                                     "subscriptions", "wallet"):
            kind, kind_ar = "profile", "قناة"
            set_user(segs[0], "https://www.twitch.tv/{u}")
    elif platform == "reddit":
        if low[:1] == ["r"] and len(segs) > 1:
            username = "r/" + segs[1]
            account_url = f"https://www.reddit.com/r/{segs[1]}/"
            kind, kind_ar = ("post", "منشور") if "comments" in low \
                else ("profile", "مجتمع")
        elif low[:1] in (["user"], ["u"]) and len(segs) > 1:
            kind, kind_ar = "profile", "حساب"
            set_user(segs[1], "https://www.reddit.com/user/{u}/")
        else:
            kind, kind_ar = "post", "منشور"
    return {"kind": kind, "kind_ar": kind_ar,
            "username": username, "account_url": account_url}


_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "si", "feature", "igsh", "igshid", "_t", "_r",
    "s", "t", "share_id", "sender_device", "is_from_webapp",
    "fbclid", "gclid", "ref_src", "ref_url",
}

_CANONICAL_HOSTS = {
    "www.youtube.com": "youtube.com", "m.youtube.com": "youtube.com",
    "music.youtube.com": "youtube.com",
    "www.instagram.com": "instagram.com",
    "www.tiktok.com": "tiktok.com", "m.tiktok.com": "tiktok.com",
    "www.facebook.com": "facebook.com", "m.facebook.com": "facebook.com",
    "www.x.com": "x.com", "mobile.twitter.com": "twitter.com",
    "www.twitter.com": "twitter.com",
    "www.vimeo.com": "vimeo.com",
    "www.dailymotion.com": "dailymotion.com",
    "www.soundcloud.com": "soundcloud.com", "m.soundcloud.com": "soundcloud.com",
    "www.twitch.tv": "twitch.tv", "m.twitch.tv": "twitch.tv",
    "www.reddit.com": "reddit.com", "old.reddit.com": "reddit.com",
    "np.reddit.com": "reddit.com",
}


def canonical_url(url):
    """Stable form for the file_id cache: tracking params stripped,
    meaningful ones (v=…) kept, order normalized."""
    parts = urllib.parse.urlparse(url)
    host = (parts.hostname or "").lower()
    host = _CANONICAL_HOSTS.get(host, host)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
             if k not in _TRACKING_PARAMS]
    query.sort()
    return urllib.parse.urlunparse(
        ("https", host, parts.path.rstrip("/") or "/", "",
         urllib.parse.urlencode(query), ""))


def cache_key(url, option_sig):
    """Cache identity = canonical link + exact chosen option."""
    raw = canonical_url(url) + "|" + option_sig
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def option_signature(option):
    """Stable signature of a chosen option for the file_id cache."""
    clip = option.get("clip")
    clip_sig = f"{int(clip[0])}-{int(clip[1])}" if clip else "-"
    return (f"{option.get('kind')}|h={option.get('height') or '-'}"
            f"|b={option.get('bitrate') or '-'}"
            f"|t={option.get('target_mb') or '-'}|c={clip_sig}")


# ---------------------------------------------------------------- parsing
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_timestamp(text):
    """'2:10' / '1:02:03' / '90' (seconds) -> int seconds, or None."""
    s = (text or "").strip().translate(_AR_DIGITS)
    if not s:
        return None
    if re.fullmatch(r"\d+", s):
        return int(s)
    m = re.fullmatch(r"(?:(\d+):)?([0-5]?\d):([0-5]\d)", s)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    return hours * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def parse_clip(text):
    """'2:10-2:40' / '2:10 إلى 2:40' -> (start, end) seconds.

    Raises LinkRefused with guidance on any malformed range."""
    s = (text or "").strip().translate(_AR_DIGITS)
    s = s.replace("إلى", "-").replace("الى", "-").replace("–", "-") \
         .replace("—", "-")
    parts = [p.strip() for p in s.split("-") if p.strip()]
    if len(parts) != 2:
        raise LinkRefused("صيغة القصّ: بداية-نهاية، مثال: 2:10-2:40")
    start, end = parse_timestamp(parts[0]), parse_timestamp(parts[1])
    if start is None or end is None:
        raise LinkRefused("صيغة القصّ: بداية-نهاية، مثال: 2:10-2:40 "
                          "(دقائق:ثوانٍ)")
    if end <= start:
        raise LinkRefused("نهاية القصّ يجب أن تكون بعد بدايته.")
    if end - start > MAX_DURATION_S:
        raise LinkRefused(f"الجزء المقصوص أطول من الحد "
                          f"({MAX_DURATION_S // 60} دقيقة).")
    return start, end


def fmt_size(num_bytes):
    if not num_bytes:
        return "حجم غير معلن"
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f}GB"
    if mb >= 1:
        return f"{mb:.1f}MB"
    return f"{num_bytes / 1024:.0f}KB"


def fmt_duration(seconds):
    if not seconds:
        return "مدة غير معلنة"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def compress_bitrates(target_mb, duration_s):
    """(video_kbps, audio_kbps) to land under target_mb.

    Budget = target bits / duration, 8% container headroom; audio is
    clamped 64–128kbps, video never below 100kbps."""
    if not duration_s or duration_s <= 0:
        raise LinkRefused("مدة المقطع غير معروفة، فلا أستطيع حساب "
                          "ضغط دقيق.")
    total_kbps = target_mb * 1024 * 8 / duration_s * 0.92
    audio = 128 if total_kbps > 700 else 96 if total_kbps > 350 else 64
    video = max(100, int(total_kbps - audio))
    return video, audio


# ---------------------------------------------------------------- yt-dlp
def _ydl_opts(platform, extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "http_headers": {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        },
        "concurrent_fragment_downloads": 4,
        "restrictfilenames": True,
        "windowsfilenames": True,
        "allowed_extractors": list(ALLOWED_EXTRACTORS),
        # Never any credential material, whatever the environment holds.
        "cookiefile": None,
        "cookiesfrombrowser": None,
        "username": None,
        "password": None,
        "geo_bypass": False,
    }
    if platform != "youtube":
        # TLS impersonation (curl-cffi) materially helps TikTok /
        # Instagram / Facebook answer datacenter IPs. Optional: any
        # failure to set it up just means plain requests.
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            opts["impersonate"] = ImpersonateTarget.from_str("chrome")
        except Exception:
            pass
    if extra:
        opts.update(extra)
    return opts


_LOGIN_HINTS = (
    "login required", "log in", "sign in", "private",
    "age-restricted", "age restricted", "confirm your age",
    "not a bot", "cookies", "authentication",
    "this account is private", "requested content is not available",
    "rate-limit", "rate limit", "too many requests", "http error 429",
    "http error 401", "http error 403", "drm",
)


def friendly_error(exc, platform_ar="المنصة"):
    """Map a yt-dlp/network failure to an honest Arabic explanation.
    Never leaks raw internals, never promises a workaround."""
    text = str(exc).lower()
    if "drm" in text:
        return ("🔒 هذا المحتوى محمي بـDRM، ولا أتجاوز حماية DRM "
                "أبدًا. جرّب رابطًا عامًا آخر.")
    if any(h in text for h in _LOGIN_HINTS):
        return (f"🔒 {platform_ar} تطلب تسجيل دخول لهذا الرابط "
                "(حساب خاص، أو ستوري خلف جدار الدخول، أو حظر مؤقت "
                "لعنوان الخادم). هذا البوت لا يسجّل دخولًا ولا يطلب "
                "كلمة مرور أو كوكيز أبدًا، فلا أستطيع جلب هذا "
                "المحتوى. جرّب رابط منشور عام آخر.")
    if "unavailable" in text or "removed" in text or "404" in text \
            or "not found" in text or "does not exist" in text:
        return ("❌ المحتوى غير متاح: محذوف، أو الرابط ناقص، أو "
                "مقيّد في بلد الخادم. تأكد من الرابط وأعد المحاولة.")
    if "unsupported url" in text:
        return ("❌ هذا الرابط من المنصة لكنه ليس رابط منشور/مقطع "
                "مباشرًا (ربما صفحة حساب أو قناة أو قائمة طويلة). "
                "أرسل رابط المقطع نفسه.")
    if "certificate" in text or "ssl" in text or "timed out" in text \
            or "timeout" in text or "connection" in text:
        return ("⏳ انتهت مهلة الاتصال بالمنصة. جرّب مرة أخرى بعد "
                "قليل.")
    if "max_filesize" in text or "larger than" in text \
            or "file is larger" in text:
        return (f"📦 الملف أكبر من حدّ الإرسال "
                f"({MAX_SEND_MB:.0f}MB). اختر جودة أقل أو خيار "
                "الضغط الذكي.")
    return ("❌ تعذّر جلب هذا الرابط من المنصة الآن. قد تكون المنصة "
            "غيّرت شيئًا أو حظرت الخادم مؤقتًا — جرّب رابطًا عامًا "
            "آخر، وإن تكرر الفشل فالمحرك يحتاج تحديثًا.")


def normalize_info(info, url):
    """Pure shaping of raw yt-dlp info into our compact dict.

    Albums/carousels (playlist type with <= ALBUM_MAX entries) keep
    every entry; longer lists are refused honestly. Live streams are
    refused. Raises LinkRefused."""
    if not info:
        raise LinkRefused(friendly_error("unavailable"))
    entries = []
    if info.get("_type") == "playlist":
        raw_entries = [e for e in (info.get("entries") or []) if e]
        if len(raw_entries) > ALBUM_MAX:
            raise LinkRefused(
                f"📋 هذا الرابط قائمة طويلة ({len(raw_entries)} عنصرًا: "
                "قناة أو بلاي ليست)، ولا أنزّل القوائم الطويلة. أرسل "
                "رابط المقطع نفسه، أو ألبومًا/كاروسيل حتى "
                f"{ALBUM_MAX} فيديوهات.")
        if len(raw_entries) > 1:
            entries = raw_entries
        elif raw_entries:
            info = raw_entries[0]
    if info.get("is_live") or info.get("live_status") == "is_live":
        raise LinkRefused("🔴 البثوث المباشرة غير مدعومة — أرسل رابط "
                          "مقطع منشور (أو مقطع Twitch ‏clip بعد انتهائه).")
    for entry in entries:
        if entry.get("is_live") or entry.get("live_status") == "is_live":
            raise LinkRefused("🔴 أحد عناصر هذا الرابط بث مباشر، "
                              "والبثوث غير مدعومة.")
    duration = info.get("duration")
    if entries:
        durations = [e.get("duration") for e in entries
                     if e.get("duration")]
        duration = sum(durations) if durations else None
    return {
        "id": str(info.get("id") or ""),
        "title": (info.get("title") or "بدون عنوان").strip(),
        "uploader": (info.get("uploader") or info.get("channel")
                     or "").strip(),
        "duration": duration,
        "webpage_url": info.get("webpage_url") or url,
        "formats": info.get("formats") or [],
        "thumbnails": info.get("thumbnails") or [],
        "thumbnail": info.get("thumbnail"),
        "entries": entries,
        "entry_count": len(entries) if entries else 1,
        "is_album": bool(entries),
        "ext": info.get("ext"),
    }


def _attempt_opts(platform, extra=None):
    """Ordered yt-dlp option variants for public extraction.

    Datacenter IPs get challenged differently per platform/client, so
    a failed attempt falls through to the next public variant:
    TLS impersonation targets for social platforms, alternate
    YouTube player clients (mweb/android_vr/ios/tv_embedded).
    No variant carries cookies or any credential."""
    base = _ydl_opts(platform, extra)
    variants = [base]
    if platform == "youtube":
        for client in ("mweb", "android_vr", "ios", "tv_embedded"):
            variant = dict(base)
            variant["extractor_args"] = {
                "youtube": {"player_client": [client]}}
            variants.append(variant)
    else:
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            for target in ("safari", "firefox"):
                variant = dict(base)
                variant["impersonate"] = ImpersonateTarget.from_str(target)
                variants.append(variant)
        except Exception:
            pass
        plain = dict(base)
        plain.pop("impersonate", None)
        variants.append(plain)
    return variants


def probe(url, platform):
    """Metadata only (no download). Returns normalize_info() dict with
    real format data for the quality buttons. Raises LinkRefused."""
    import yt_dlp
    info, last_exc = None, None
    for opts in _attempt_opts(platform):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except Exception as exc:  # try next public variant
            last_exc = exc
    if info is None:
        raise LinkRefused(friendly_error(
            last_exc, PLATFORMS[platform][0])) from last_exc
    try:
        return normalize_info(info, url)
    except LinkRefused as exc:
        if str(exc).startswith(("📋", "🔴")):
            raise
        raise LinkRefused(friendly_error(
            "unavailable", PLATFORMS[platform][0])) from exc


def _format_size(fmt):
    return fmt.get("filesize") or fmt.get("filesize_approx") or 0


def quality_options(info):
    """Deduped video quality ladder from REAL format data.

    One option per height (best bitrate at that height), estimated
    size = video stream + best audio stream when separate. Sorted
    high→low, capped at 6. Each: {height, width, size, label, fits}."""
    formats = info.get("formats") or []
    duration = info.get("duration") or 0
    audio_best = 0
    for f in formats:
        if f.get("acodec") not in (None, "none") \
                and f.get("vcodec") in (None, "none"):
            size = _format_size(f)
            if not size and f.get("abr") and duration:
                size = int(f["abr"] * 1000 / 8 * duration)
            audio_best = max(audio_best, size or 0)
    by_height = {}
    for f in formats:
        if f.get("vcodec") in (None, "none"):
            continue
        height = f.get("height")
        if not height:
            continue
        size = _format_size(f)
        if not size and f.get("tbr") and duration:
            size = int(f["tbr"] * 1000 / 8 * duration)
        if f.get("acodec") in (None, "none"):
            size = (size or 0) + audio_best
        current = by_height.get(height)
        score = (f.get("tbr") or 0)
        if current is None or score > current["_score"]:
            by_height[height] = {
                "height": int(height),
                "width": int(f.get("width") or 0),
                "size": int(size or 0),
                "_score": score,
            }
    options = [by_height[h] for h in sorted(by_height, reverse=True)]
    if len(options) > 6:
        keep = [options[0]]
        step = (len(options) - 1) / 5
        for i in range(1, 6):
            cand = options[round(i * step)]
            if cand not in keep:
                keep.append(cand)
        options = keep
    for opt in options:
        opt.pop("_score", None)
        dims = f"{opt['width']}×{opt['height']}" if opt["width"] \
            else f"{opt['height']}p"
        opt["label"] = f"🎬 {dims} — {fmt_size(opt['size'])}"
        opt["fits"] = not opt["size"] or opt["size"] <= MAX_SEND_BYTES
        if not opt["fits"]:
            opt["label"] += " ⚠️ أكبر من حد الإرسال"
    return options


def best_fitting_option(options):
    """Highest quality whose known size fits the send ceiling.
    Unknown-size options count as fitting (the real file is checked
    again before sending). None when every known size overshoots."""
    for opt in options:
        if opt.get("fits", True):
            return opt
    return None


def oversize_alternatives(options, chosen_height):
    """For an oversize quality pick: the best lower quality that fits
    (or None) — the caller also always offers smart compression."""
    lower = [o for o in options
             if o["height"] < (chosen_height or 10 ** 9)]
    return best_fitting_option(lower)


def best_thumbnail(info):
    """Highest-resolution thumbnail URL from real metadata, or None."""
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    if thumbs:
        best = max(thumbs, key=lambda t: (t.get("width") or 0)
                   * (t.get("height") or 0))
        return best["url"]
    return info.get("thumbnail")


def _format_selector(height):
    if height:
        return (f"bv*[height<={int(height)}]+ba/"
                f"b[height<={int(height)}]/bv*+ba/b")
    return "bv*+ba/b"


def build_download_opts(platform, option, workdir):
    """Pure yt-dlp option builder for one chosen option (testable).
    No credential keys ever carry a value."""
    kind = option.get("kind") or "video"
    clip = option.get("clip")
    outtmpl = os.path.join(workdir, "media.%(ext)s")
    extra = {"outtmpl": outtmpl}
    if kind == "mp3":
        extra["format"] = "ba/b"
        extra["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": str(option.get("bitrate") or 192),
        }]
        extra["max_filesize"] = MAX_SEND_BYTES
    elif kind == "thumb":
        extra.update({"skip_download": True, "writethumbnail": True,
                      "format": "bv*+ba/b"})
    elif kind == "compress":
        extra["format"] = _format_selector(option.get("height") or 1080)
        extra["merge_output_format"] = "mp4"
        extra["max_filesize"] = MAX_SOURCE_BYTES
    else:  # video / file / album item — original streams, no re-encode
        extra["format"] = _format_selector(option.get("height"))
        extra["merge_output_format"] = "mp4"
        extra["max_filesize"] = MAX_SEND_BYTES
    if clip:
        from yt_dlp.utils import download_range_func
        extra["download_ranges"] = download_range_func(
            None, [(int(clip[0]), int(clip[1]))])
        extra["force_keyframes_at_cuts"] = False
    return _ydl_opts(platform, extra)


def _progress_guard(cancel_event, deadline, progress_cb):
    """yt-dlp progress hook: cancel + hard timeout + throttled %."""
    state = {"last": 0.0}

    def hook(d):
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelled()
        if deadline is not None and time.time() > deadline:
            raise LinkRefused(
                f"⏳ تجاوز التنزيل المهلة العملية "
                f"({JOB_TIMEOUT_S // 60} دقائق) فأُوقف. جرّب جودة "
                "أقل أو قصّ جزءًا من المقطع.")
        if progress_cb and d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            now = time.time()
            if total and now - state["last"] >= 3:
                state["last"] = now
                try:
                    progress_cb(min(99, int(done * 100 / total)))
                except Exception:
                    pass
    return hook


def _run_ydl(url, platform, opts, cancel_event=None, progress_cb=None):
    import yt_dlp
    deadline = time.time() + JOB_TIMEOUT_S
    extra = {k: v for k, v in opts.items()
             if k not in ("impersonate", "extractor_args")}
    last_exc = None
    for variant in _attempt_opts(platform, extra):
        variant = dict(variant)
        variant["progress_hooks"] = [
            _progress_guard(cancel_event, deadline, progress_cb)]
        try:
            with yt_dlp.YoutubeDL(variant) as ydl:
                return ydl.extract_info(url, download=True)
        except (JobCancelled, LinkRefused):
            raise
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled() from exc
            last_exc = exc
    raise LinkRefused(friendly_error(
        last_exc, PLATFORMS[platform][0])) from last_exc


def _work_files(workdir):
    return [os.path.join(workdir, name) for name in os.listdir(workdir)
            if os.path.isfile(os.path.join(workdir, name))
            and not name.endswith((".part", ".ytdl"))]


def _check_sendable(path):
    size = os.path.getsize(path)
    if size == 0:
        raise LinkRefused(friendly_error("unavailable"))
    if size > MAX_SEND_BYTES:
        raise LinkRefused(
            f"📦 الناتج {fmt_size(size)} أكبر من حدّ إرسال تيليجرام "
            f"للبوتات ({MAX_SEND_MB:.0f}MB). اختر جودة أقل أو "
            "الضغط الذكي.")
    return size


def download_media(url, platform, option, workdir, cancel_event=None,
                   progress_cb=None):
    """Download one chosen option into workdir.

    option kinds: video|file|mp3|ogg|thumb|compress|gif|frames|subs
    Returns (path_or_paths, meta) where meta["send_kind"] tells the
    caller how to send: video|file|mp3|voice|thumb|animation|
    photo_album|documents. Raises LinkRefused / JobCancelled."""
    kind = option.get("kind") or "video"
    clip = option.get("clip")
    duration = option.get("duration")
    if duration and duration > MAX_DURATION_S and not clip \
            and kind not in ("thumb", "subs"):
        raise LinkRefused(
            f"⏱️ مدة المقطع {fmt_duration(duration)} تتجاوز حدّ "
            f"البوت ({MAX_DURATION_S // 60} دقيقة). استخدم القصّ "
            "من–إلى لجلب جزء منه.")
    if kind == "subs":
        return download_subtitles(url, platform, workdir,
                                  cancel_event, progress_cb)
    fetch_option = dict(option)
    if kind == "gif":
        fetch_option = {"kind": "video", "height": 480,
                        "clip": clip or (0, 10)}
    elif kind == "frames":
        fetch_option = {"kind": "video", "height": 720, "clip": clip}
    elif kind == "ogg":
        fetch_option = {"kind": "mp3", "bitrate": 128, "clip": clip}
    opts = build_download_opts(platform, fetch_option, workdir)
    if option.get("playlist_item"):
        opts["noplaylist"] = False
        opts["playlist_items"] = str(int(option["playlist_item"]))
    info = _run_ydl(url, platform, opts, cancel_event, progress_cb)
    info = normalize_info(info or {}, url) \
        if not (info or {}).get("entries") else (info or {})
    files = _work_files(workdir)
    if not files:
        raise LinkRefused(friendly_error("unavailable",
                                         PLATFORMS[platform][0]))
    meta = {
        "title": (info.get("title") or "media").strip(),
        "uploader": (info.get("uploader") or info.get("channel")
                     or "").strip(),
        "duration": info.get("duration") or duration,
        "width": info.get("width"), "height": info.get("height"),
    }
    if kind == "thumb":
        images = [f for f in files if f.lower().endswith(
            (".jpg", ".jpeg", ".png", ".webp"))]
        if not images:
            raise LinkRefused("🖼️ لا توجد صورة غلاف متاحة لهذا "
                              "الرابط.")
        path = max(images, key=os.path.getsize)
        meta.update(send_kind="thumb", size=_check_sendable(path))
        return path, meta
    if kind in ("mp3", "ogg"):
        audios = [f for f in files if f.lower().endswith(
            (".mp3", ".m4a", ".opus", ".ogg", ".webm"))]
        if not audios:
            raise LinkRefused("🎵 تعذّر استخراج الصوت من هذا الرابط.")
        path = max(audios, key=os.path.getsize)
        if kind == "ogg":
            path = convert_voice(path, workdir)
            meta.update(send_kind="voice", size=_check_sendable(path))
        else:
            meta.update(send_kind="mp3", size=_check_sendable(path))
        return path, meta
    videos = [f for f in files if f.lower().endswith(
        (".mp4", ".mkv", ".webm", ".mov"))]
    path = max(videos or files, key=os.path.getsize)
    if kind == "compress":
        target_mb = float(option.get("target_mb") or 25)
        clip_dur = (clip[1] - clip[0]) if clip else \
            (info.get("duration") or duration)
        path = compress_file(path, target_mb, clip_dur, workdir)
        _fill_dimensions(meta, path)
        meta.update(send_kind="video", size=_check_sendable(path))
        return path, meta
    if kind == "gif":
        gif = make_gif(path, workdir)
        _fill_dimensions(meta, gif)
        meta.update(send_kind="animation", size=_check_sendable(gif))
        return gif, meta
    if kind == "frames":
        _fill_dimensions(meta, path)
        frames = extract_frames(path, workdir, count=5)
        if not frames:
            raise LinkRefused("🎞️ تعذّر استخراج إطارات من هذا "
                              "المقطع.")
        for frame in frames:
            _check_sendable(frame)
        meta.update(send_kind="photo_album",
                    size=sum(os.path.getsize(f) for f in frames))
        return frames, meta
    _fill_dimensions(meta, path)
    meta.update(send_kind="file" if kind == "file" else "video",
                size=_check_sendable(path))
    return path, meta


def download_album(url, platform, workdir, cancel_event=None,
                   progress_cb=None, height=1080):
    """Every video of an album/carousel (<= ALBUM_MAX), best quality
    that fits per item. Returns ([paths], meta). Items that fail the
    size ceiling abort honestly rather than sending a partial album
    silently — the caller reports the reason."""
    opts = _ydl_opts(platform, {
        "outtmpl": os.path.join(
            workdir, "item-%(playlist_index)02d.%(ext)s"),
        "format": _format_selector(height),
        "merge_output_format": "mp4",
        "max_filesize": MAX_SEND_BYTES,
        "noplaylist": False,
        "playlist_items": f"1-{ALBUM_MAX}",
    })
    info = _run_ydl(url, platform, opts, cancel_event, progress_cb)
    files = sorted(f for f in _work_files(workdir)
                   if f.lower().endswith((".mp4", ".mkv", ".webm",
                                           ".mov")))
    if not files:
        raise LinkRefused(friendly_error("unavailable",
                                         PLATFORMS[platform][0]))
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled()
    total = 0
    for path in files:
        total += _check_sendable(path)
    meta = {
        "title": ((info or {}).get("title") or "ألبوم").strip(),
        "uploader": ((info or {}).get("uploader") or "").strip(),
        "duration": None, "send_kind": "video_album",
        "size": total, "count": len(files),
    }
    return files, meta


def download_subtitles(url, platform, workdir, cancel_event=None,
                       progress_cb=None):
    """Public subtitles/captions only (manual + automatic), Arabic
    and English, as .srt documents. Honest refusal when the platform
    publishes none. No login is ever used to reach them."""
    opts = _ydl_opts(platform, {
        "outtmpl": os.path.join(workdir, "subs.%(ext)s"),
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["ar", "en"],
        "subtitlesformat": "srt/best",
        "format": "bv*+ba/b",
    })
    info = _run_ydl(url, platform, opts, cancel_event, progress_cb)
    files = sorted(f for f in _work_files(workdir)
                   if f.lower().endswith((".srt", ".vtt", ".ass",
                                           ".ttml")))
    if not files:
        raise LinkRefused(
            "💬 لا توجد ترجمات عربية أو إنجليزية منشورة علنًا لهذا "
            "المقطع (يدوية أو تلقائية). جرّب مقطعًا آخر.")
    for path in files:
        _check_sendable(path)
    meta = {
        "title": ((info or {}).get("title") or "ترجمات").strip(),
        "uploader": ((info or {}).get("uploader") or "").strip(),
        "duration": (info or {}).get("duration"),
        "send_kind": "documents",
        "size": sum(os.path.getsize(f) for f in files),
        "count": len(files),
    }
    return files, meta


def convert_voice(path, workdir):
    """Any audio -> OGG/Opus voice message (Telegram sendVoice)."""
    out = os.path.join(workdir, "voice.ogg")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", path,
           "-vn", "-c:a", "libopus", "-b:a", "64k", out]
    try:
        subprocess.run(cmd, check=True, timeout=JOB_TIMEOUT_S,
                       capture_output=True, text=True)
    except Exception as exc:
        raise LinkRefused("❌ تعذّر تحويل الصوت إلى رسالة صوتية "
                          "في بيئة الخادم الحالية.") from exc
    return out


def make_gif(path, workdir, fps=12, width=480):
    """Short GIF via ffmpeg palette (quality + small size)."""
    palette = os.path.join(workdir, "palette.png")
    out = os.path.join(workdir, "clip.gif")
    vf = f"fps={fps},scale={width}:-1:flags=lanczos"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", path,
             "-vf", vf + ",palettegen", palette],
            check=True, timeout=JOB_TIMEOUT_S,
            capture_output=True, text=True)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", path,
             "-i", palette, "-lavfi",
             vf + " [x]; [x][1:v] paletteuse", out],
            check=True, timeout=JOB_TIMEOUT_S,
            capture_output=True, text=True)
    except Exception as exc:
        raise LinkRefused("❌ تعذّر تحويل المقطع إلى GIF في بيئة "
                          "الخادم الحالية.") from exc
    return out


def extract_frames(path, workdir, count=5):
    """`count` still frames spread across the clip (cover hunting)."""
    duration = probe_duration(path)
    if not duration or duration <= 0:
        return []
    frames = []
    for i in range(count):
        at = duration * (i + 0.5) / count
        out = os.path.join(workdir, f"frame-{i + 1}.jpg")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}",
                 "-i", path, "-frames:v", "1", "-q:v", "2", out],
                check=True, timeout=120, capture_output=True,
                text=True)
        except Exception:
            continue
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            frames.append(out)
    return frames


def compress_file(path, target_mb, duration_s, workdir):
    """ffmpeg re-encode to land under target_mb (smart compression).
    One retry at 82% bitrate if the first pass overshoots."""
    if os.path.getsize(path) <= target_mb * 1024 * 1024:
        return path
    if not duration_s:
        duration_s = probe_duration(path)
    video_kbps, audio_kbps = compress_bitrates(target_mb, duration_s)
    out = os.path.join(workdir, "compressed.mp4")
    for attempt in range(2):
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", path,
            "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k",
            "-bufsize", f"{video_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k",
            "-movflags", "+faststart", out,
        ]
        try:
            subprocess.run(cmd, check=True, timeout=JOB_TIMEOUT_S,
                           capture_output=True, text=True)
        except Exception as exc:
            raise LinkRefused("❌ تعذّر ضغط المقطع في بيئة الخادم "
                              "الحالية.") from exc
        if os.path.getsize(out) <= target_mb * 1024 * 1024 * 1.02:
            return out
        video_kbps = int(video_kbps * 0.82)
    return out


def probe_duration(path):
    """Seconds via ffprobe, or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=30, check=True)
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:
        return None


def probe_dimensions(path):
    """(width, height, duration) via ffprobe, Nones when unknown."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-show_entries", "format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=30, check=True)
        data = json.loads(out.stdout)
        stream = (data.get("streams") or [{}])[0]
        dur = (data.get("format") or {}).get("duration")
        return (stream.get("width"), stream.get("height"),
                int(float(dur)) if dur else None)
    except Exception:
        return None, None, None


def _fill_dimensions(meta, path):
    """Fill missing width/height/duration from the file itself."""
    if meta.get("width") and meta.get("height") \
            and meta.get("duration"):
        return meta
    width, height, dur = probe_dimensions(path)
    if not meta.get("width") and width:
        meta["width"] = width
    if not meta.get("height") and height:
        meta["height"] = height
    if not meta.get("duration") and dur:
        meta["duration"] = dur
    return meta


def dims_text(meta):
    """'1080×1920' or an honest 'الدقة غير معلنة' — never None."""
    if meta.get("width") and meta.get("height"):
        return f"{meta['width']}×{meta['height']}"
    return "الدقة غير معلنة"


# ---------------------------------------------------------------- queue
class Job:
    """One queued unit of work with cancel support."""

    def __init__(self, user_id, fn, label=""):
        self.id = uuid.uuid4().hex[:10]
        self.user_id = user_id
        self.fn = fn
        self.label = label
        self.cancel_event = threading.Event()
        self.status = "pending"      # pending|running|done|cancelled
        self.created = time.time()


class FairQueue:
    """Parallel workers (default 3) with per-user fairness.

    Scheduling: among pending jobs pick the one whose user currently
    has the fewest running jobs (ties broken FIFO), so one heavy user
    can never starve everyone else. A user may hold at most
    PER_USER_MAX pending+running jobs. Jobs are callables taking the
    Job itself (for cancel_event); each reports its own user-facing
    errors, and a crashing job never kills a worker."""

    def __init__(self, workers=MAX_PARALLEL, maxsize=QUEUE_MAX,
                 per_user_max=PER_USER_MAX):
        self._workers_n = max(1, workers)
        self._maxsize = maxsize
        self._per_user_max = per_user_max
        self._lock = threading.Lock()
        self._pending = []           # [Job]
        self._running = {}           # job_id -> Job
        self._started = {}           # user_id -> jobs started (fairness)
        self._threads = []

    def _ensure_workers(self):
        alive = [t for t in self._threads if t.is_alive()]
        self._threads = alive
        while len(self._threads) < self._workers_n:
            t = threading.Thread(target=self._run,
                                 name="haris-download-worker",
                                 daemon=True)
            t.start()
            self._threads.append(t)

    def enqueue(self, user_id, fn, label=""):
        """Queue fn(job). Returns (job, position) where position is
        1-based among pending (0 = starts immediately), or
        (None, reason) with reason 'per_user' | 'full'."""
        with self._lock:
            mine = sum(1 for j in self._pending
                       if j.user_id == user_id) + \
                sum(1 for j in self._running.values()
                    if j.user_id == user_id)
            if mine >= self._per_user_max:
                return None, "per_user"
            if len(self._pending) >= self._maxsize:
                return None, "full"
            job = Job(user_id, fn, label)
            self._pending.append(job)
            position = 0 if len(self._running) < self._workers_n \
                else len(self._pending)
            self._ensure_workers()
            return job, position

    def cancel(self, job_id, user_id=None):
        """Cancel a pending (removed) or running (flagged) job.
        When user_id is given, only that user's job can be cancelled.
        Returns True when something was cancelled."""
        with self._lock:
            for job in list(self._pending):
                if job.id == job_id and \
                        (user_id is None or job.user_id == user_id):
                    self._pending.remove(job)
                    job.status = "cancelled"
                    job.cancel_event.set()
                    return True
            job = self._running.get(job_id)
            if job and (user_id is None or job.user_id == user_id):
                job.cancel_event.set()
                return True
            return False

    def snapshot(self):
        with self._lock:
            return {"running": len(self._running),
                    "pending": len(self._pending),
                    "workers": self._workers_n}

    def _pick_next_locked(self):
        if not self._pending:
            return None
        # Fewest jobs started so far wins (running jobs already
        # counted at their start), ties FIFO: a user who just got a
        # slot yields the next one to a waiting newcomer.
        best = min(
            range(len(self._pending)),
            key=lambda i: (self._started.get(
                self._pending[i].user_id, 0), i))
        job = self._pending.pop(best)
        self._started[job.user_id] = \
            self._started.get(job.user_id, 0) + 1
        return job

    def _run(self):
        while True:
            with self._lock:
                job = self._pick_next_locked()
                if job is None:
                    return
                job.status = "running"
                self._running[job.id] = job
            try:
                job.fn(job)
                job.status = "cancelled" if job.cancel_event.is_set() \
                    else "done"
            except JobCancelled:
                job.status = "cancelled"
            except Exception as exc:  # job reports its own errors
                job.status = "done"
                print("download job error:", type(exc).__name__, exc)
            finally:
                with self._lock:
                    self._running.pop(job.id, None)


# ---------------------------------------------------------------- storage
class Store:
    """SQLite: Telegram file_id cache (ذاكرة برقية) + simple stats.

    file_id column holds one id, or a JSON list of ids for albums /
    frames / subtitle documents. Stats are plain counters plus a
    per-user daily count for fair limits. Thread-safe via a lock."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with self._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS media_cache ("
                " cache_key TEXT PRIMARY KEY, file_id TEXT,"
                " kind TEXT, title TEXT, created_ts REAL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS counters ("
                " name TEXT PRIMARY KEY, value INTEGER DEFAULT 0)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS user_daily ("
                " user_id INTEGER, day TEXT, count INTEGER DEFAULT 0,"
                " PRIMARY KEY (user_id, day))")

    def _conn(self):
        return sqlite3.connect(self.path, timeout=10)

    # -- file_id cache
    def cache_get(self, key):
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT file_id, kind, title FROM media_cache"
                    " WHERE cache_key=?", (key,)).fetchone()
            if not row:
                return None
            return {"file_id": row[0], "kind": row[1],
                    "title": row[2]}
        except Exception:
            return None

    def cache_put(self, key, file_id, kind, title):
        if not file_id:
            return
        if isinstance(file_id, (list, tuple)):
            file_id = json.dumps(list(file_id))
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO media_cache"
                    " (cache_key, file_id, kind, title, created_ts)"
                    " VALUES (?,?,?,?,?)"
                    " ON CONFLICT(cache_key) DO UPDATE SET"
                    " file_id=excluded.file_id, kind=excluded.kind,"
                    " title=excluded.title",
                    (key, file_id, kind, (title or "")[:200],
                     time.time()))
        except Exception as exc:
            print("cache put error:", type(exc).__name__)

    def cache_drop(self, key):
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "DELETE FROM media_cache WHERE cache_key=?",
                    (key,))
        except Exception:
            pass

    def cache_size(self):
        try:
            with self._lock, self._conn() as conn:
                return conn.execute(
                    "SELECT COUNT(*) FROM media_cache").fetchone()[0]
        except Exception:
            return 0

    # -- stats + fair daily limit
    def bump(self, name, by=1):
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO counters (name, value) VALUES (?,?)"
                    " ON CONFLICT(name) DO UPDATE SET"
                    " value=value+excluded.value", (name, by))
        except Exception:
            pass

    def counter(self, name):
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT value FROM counters WHERE name=?",
                    (name,)).fetchone()
            return row[0] if row else 0
        except Exception:
            return 0

    def user_today(self, user_id, day=None):
        day = day or time.strftime("%Y-%m-%d", time.gmtime())
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT count FROM user_daily"
                    " WHERE user_id=? AND day=?",
                    (user_id, day)).fetchone()
            return row[0] if row else 0
        except Exception:
            return 0

    def user_bump(self, user_id, day=None):
        day = day or time.strftime("%Y-%m-%d", time.gmtime())
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO user_daily (user_id, day, count)"
                    " VALUES (?,?,1)"
                    " ON CONFLICT(user_id, day) DO UPDATE SET"
                    " count=count+1", (user_id, day))
        except Exception:
            pass

    def stats(self):
        return {
            "requests": self.counter("requests"),
            "downloads": self.counter("downloads"),
            "cache_hits": self.counter("cache_hits"),
            "failures": self.counter("failures"),
            "bytes_sent": self.counter("bytes_sent"),
            "cache_entries": self.cache_size(),
        }


def cached_ids(cached):
    """file_id list from a cache row (single id or JSON list)."""
    raw = (cached or {}).get("file_id") or ""
    if raw.startswith("["):
        try:
            return [x for x in json.loads(raw) if x]
        except Exception:
            return []
    return [raw] if raw else []


# ---------------------------------------------------------------- telegram
_SEND_METHODS = {
    "video": ("sendVideo", "video", "video/mp4"),
    "file": ("sendDocument", "document", "application/octet-stream"),
    "mp3": ("sendAudio", "audio", "audio/mpeg"),
    "voice": ("sendVoice", "voice", "audio/ogg"),
    "thumb": ("sendPhoto", "photo", "image/jpeg"),
    "animation": ("sendAnimation", "animation", "video/mp4"),
}


def retry_after_seconds(data):
    """Telegram flood-control wait from an API error dict, or None."""
    if not isinstance(data, dict) or data.get("ok"):
        return None
    if data.get("error_code") != 429:
        return None
    params = data.get("parameters") or {}
    wait = params.get("retry_after")
    return int(wait) if wait else 5


def extract_file_id(result, kind):
    """file_id from a Telegram send result, by media kind."""
    if not isinstance(result, dict):
        return None
    msg = result.get("result") or {}
    if isinstance(msg, list):
        msg = msg[0] if msg else {}
    if kind in ("video", "animation"):
        media = msg.get("video") or msg.get("animation") or {}
        return media.get("file_id")
    if kind == "mp3":
        return (msg.get("audio") or {}).get("file_id")
    if kind == "voice":
        return (msg.get("voice") or {}).get("file_id")
    if kind == "thumb":
        photos = msg.get("photo") or []
        return photos[-1].get("file_id") if photos else None
    return (msg.get("document") or {}).get("file_id")


def extract_group_file_ids(result, kind):
    """All file_ids from a sendMediaGroup result, in order."""
    msgs = (result or {}).get("result") or []
    ids = []
    for msg in msgs:
        if kind == "photo":
            photos = msg.get("photo") or []
            ids.append(photos[-1].get("file_id") if photos else None)
        elif kind == "document":
            ids.append((msg.get("document") or {}).get("file_id"))
        else:
            ids.append((msg.get("video") or {}).get("file_id"))
    return [i for i in ids if i]


def _multipart_post(token, method, fields, files, timeout=300):
    """Streamed multipart POST to the Bot API with flood retry.

    fields: [(name, value)]; files: [(field, path, content_type)].
    The token lives only in the request path and is never logged.
    Retries 429 up to 5 times honoring retry_after."""
    last_error = None
    for attempt in range(6):
        boundary = "HarisDL" + uuid.uuid4().hex
        head = b""
        for name, value in fields:
            head += (f"--{boundary}\r\nContent-Disposition: "
                     f"form-data; name=\"{name}\"\r\n\r\n"
                     f"{value}\r\n").encode("utf-8")
        file_heads = []
        total = len(head)
        for field, path, ctype in files:
            fh = (f"--{boundary}\r\nContent-Disposition: form-data; "
                  f"name=\"{field}\"; "
                  f"filename=\"{os.path.basename(path)}\"\r\n"
                  f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
            file_heads.append(fh)
            total += len(fh) + os.path.getsize(path) + 2
        tail = f"--{boundary}--\r\n".encode()
        total += len(tail)
        conn = http.client.HTTPSConnection("api.telegram.org",
                                           timeout=timeout)
        try:
            conn.putrequest("POST", f"/bot{token}/{method}")
            conn.putheader(
                "Content-Type",
                f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(total))
            conn.endheaders()
            conn.send(head)
            for (field, path, ctype), fh in zip(files, file_heads):
                conn.send(fh)
                with open(path, "rb") as fhnd:
                    while True:
                        chunk = fhnd.read(256 * 1024)
                        if not chunk:
                            break
                        conn.send(chunk)
                conn.send(b"\r\n")
            conn.send(tail)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
        finally:
            conn.close()
        try:
            data = json.loads(body)
        except Exception:
            raise RuntimeError(
                f"telegram HTTP {resp.status}: {body[:200]}")
        if data.get("ok"):
            return data
        wait = retry_after_seconds(data)
        if wait is not None and attempt < 5:
            last_error = data
            time.sleep(min(wait, 120))
            continue
        raise RuntimeError(
            f"telegram {method} failed: "
            f"{data.get('description', body[:200])}")
    raise RuntimeError(f"telegram {method} flood-limited: "
                       f"{(last_error or {}).get('description', '')}")


def send_file(token, chat_id, path, kind, caption=None, title=None,
              duration=None, reply_markup=None):
    """Send one local file (streamed, flood-retried). Returns the API
    result dict; raises RuntimeError on failure."""
    method, field, ctype = _SEND_METHODS.get(
        kind, _SEND_METHODS["file"])
    lower = path.lower()
    if kind == "file" and lower.endswith(".mp4"):
        ctype = "video/mp4"
    if kind == "thumb" and lower.endswith(".png"):
        ctype = "image/png"
    if kind == "animation" and lower.endswith(".gif"):
        ctype = "image/gif"
    fields = [("chat_id", str(chat_id))]
    if caption:
        fields.append(("caption", caption[:1024]))
    if kind in ("video", "animation"):
        fields.append(("supports_streaming", "true"))
        width, height, dur = probe_dimensions(path)
        if width:
            fields.append(("width", str(width)))
        if height:
            fields.append(("height", str(height)))
        if dur or duration:
            fields.append(("duration", str(int(dur or duration))))
    if kind == "mp3":
        if title:
            fields.append(("title", title[:64]))
        if duration:
            fields.append(("duration", str(int(duration))))
    if kind == "voice" and duration:
        fields.append(("duration", str(int(duration))))
    if reply_markup:
        fields.append(("reply_markup", json.dumps(reply_markup)))
    return _multipart_post(token, method, fields,
                           [(field, path, ctype)])


def send_media_group(token, chat_id, paths, kind="video",
                     caption=None):
    """Send up to 10 local files as one album (video/photo/document).
    Returns the API result dict."""
    paths = list(paths)[:ALBUM_MAX]
    media = []
    files = []
    for i, path in enumerate(paths):
        attach = f"file{i}"
        item = {"type": kind, "media": f"attach://{attach}"}
        if i == 0 and caption:
            item["caption"] = caption[:1024]
        if kind == "video":
            item["supports_streaming"] = True
            width, height, dur = probe_dimensions(path)
            if width:
                item["width"] = width
            if height:
                item["height"] = height
            if dur:
                item["duration"] = int(dur)
        media.append(item)
        ctype = {"video": "video/mp4", "photo": "image/jpeg",
                 "document": "application/octet-stream"}[kind]
        files.append((attach, path, ctype))
    fields = [("chat_id", str(chat_id)),
              ("media", json.dumps(media))]
    return _multipart_post(token, "sendMediaGroup", fields, files)


def build_caption(meta, platform_ar, clip=None, extra=None):
    """Rich Arabic caption: title / channel / duration / size."""
    lines = [f"📥 {(meta.get('title') or 'وسائط')[:120]}"]
    bits = [platform_ar]
    if meta.get("uploader"):
        bits.append(f"👤 {meta['uploader'][:60]}")
    if meta.get("duration"):
        bits.append(f"⏱️ {fmt_duration(meta['duration'])}")
    if meta.get("width") and meta.get("height"):
        bits.append(f"🎬 {meta['width']}×{meta['height']}")
    elif meta.get("send_kind") in ("video", "file", "animation"):
        bits.append("🎬 الدقة غير معلنة")
    if meta.get("size"):
        bits.append(f"📦 {fmt_size(meta['size'])}")
    if meta.get("count"):
        bits.append(f"🧩 {meta['count']} عناصر")
    if clip:
        bits.append(f"✂️ {fmt_duration(clip[0])}–{fmt_duration(clip[1])}")
    if extra:
        bits.append(extra)
    lines.append(" · ".join(bits))
    return "\n".join(lines)[:1024]


def make_workdir():
    return tempfile.mkdtemp(prefix="haris-dl-")


def cleanup_workdir(path):
    if path:
        shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- selftest
_SELFTEST_CASES = [
    ("instagram", "ريلز إنستغرام",
     "https://www.instagram.com/reel/De2t82PPyx9/"),
    ("instagram", "ستوري إنستغرام",
     "https://www.instagram.com/stories/x28_w/"),
    ("tiktok", "تيك توك",
     "https://www.tiktok.com/@official_nct/video/7707217059339750677"),
    ("youtube", "يوتيوب",
     "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
]
_selftest_cache = {"at": 0.0, "result": None}
_selftest_lock = threading.Lock()


def _selftest_case(platform, label, url, keep_files=False):
    entry = {"platform": platform, "label": label, "url": url}
    try:
        info = probe(url, platform)
        options = quality_options(info)
        entry.update(
            probe="ok", title=info["title"][:80],
            duration=info["duration"],
            options=[{k: o[k] for k in
                      ("width", "height", "size", "fits")}
                     for o in options])
        best = best_fitting_option(options)
        if best:
            workdir = make_workdir()
            try:
                path, meta = download_media(
                    url, platform,
                    {"kind": "video", "height": best["height"],
                     "duration": info["duration"]}, workdir)
                _fill_dimensions(meta, path)
                entry.update(
                    download="ok",
                    file_bytes=os.path.getsize(path),
                    width=meta.get("width"),
                    height=meta.get("height"),
                    meta=meta)
                if keep_files:
                    entry.update(path=path, workdir=workdir)
                else:
                    cleanup_workdir(workdir)
            except Exception:
                cleanup_workdir(workdir)
                raise
        else:
            entry["download"] = "no fitting option"
    except Exception as exc:
        entry.update(probe="fail", error=str(exc)[:300])
    return entry


def selftest(progress=None, per_case_timeout=90, keep_files=False):
    """Fixed public-link proof from THIS host's network: probe +
    real download of the best fitting quality per platform.
    With keep_files, downloaded files stay on disk (entry path /
    workdir) so the caller can SEND them to the admin, then clean
    up; such runs bypass the cache. Without it, files are deleted
    and the summary is cached 6h. progress(index, total, label,
    entry_or_None) fires before and after every case."""
    with _selftest_lock:
        now = time.time()
        if not keep_files and _selftest_cache["result"] and \
                now - _selftest_cache["at"] < 6 * 3600:
            return _selftest_cache["result"]
        import yt_dlp
        results = []
        total = len(_SELFTEST_CASES)
        for index, (platform, label, url) in enumerate(
                _SELFTEST_CASES):
            if progress:
                progress(index, total, label, None)
            box = {}

            def run():
                box["entry"] = _selftest_case(
                    platform, label, url, keep_files=keep_files)

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(per_case_timeout)
            if worker.is_alive():
                entry = {"platform": platform, "label": label,
                         "url": url, "probe": "timeout",
                         "error": f"تجاوز مهلة {per_case_timeout} ثانية"}
            else:
                entry = box.get("entry") or {
                    "platform": platform, "label": label,
                    "url": url, "probe": "fail", "error": "no result"}
            results.append(entry)
            if progress:
                progress(index, total, label, entry)
        result = {"yt_dlp": yt_dlp.version.__version__,
                  "at": int(now), "results": results}
        if not keep_files:
            _selftest_cache.update(at=now, result=result)
            print("SELFTEST_RESULT",
                  json.dumps(result, ensure_ascii=False), flush=True)
        return result
