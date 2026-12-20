#!/usr/bin/env python3
"""
📥 بوت هاريس للتنزيل — بوت تيليجرام منفصل لتنزيل الوسائط العامة.

Arabic-first Telegram bot: paste a public link (YouTube, TikTok,
Instagram, Facebook, X, Vimeo, Dailymotion, SoundCloud, Twitch clips,
Reddit) and get real quality/size choices before anything downloads:
best fitting quality, per-height video, original file, MP3, OGG voice,
cover image, frames album, short GIF, public subtitles, clip
from–to, smart compression to 25/49MB, full albums/carousels up to
10 videos with per-item choice, instant file_id cache resends,
parallel fair queue with cancel + progress, group mention/reply
support, inline mode (cached videos), admin stats, fair daily limits.

Hard lines: public links only; no cookies, no login, no passwords,
no private accounts, no DRM bypass — structurally, not by promise.
Token comes from BOT_TOKEN env only and is never logged.
"""
import hashlib
import json
import os
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import downloader as dl

SESSION_TTL = 1800
DAILY_MAX = int(os.environ.get("DOWNLOAD_DAILY_MAX", "50"))

# Clean cards only: no drawn frames or ornament rules — they render
# ugly/broken in Telegram Arabic RTL. Title, blank line, simple lines.
CARD_RULE = ""
DIVIDER = ""

START_TEXT = (
    "📥 بوت هاريس للتنزيل\n\n"
    "✨ أهلًا بك! الصق رابطًا عامًا واحدًا، وسأعرض لك بطاقة "
    "أنيقة بالجودات والأحجام الحقيقية قبل أي تنزيل.\n\n"
    "🎬 فيديو  ·  🎵 صوت  ·  🧩 ألبوم  ·  💬 ترجمة\n"
    "🖼️ غلاف  ·  🎞️ إطارات  ·  🎠 GIF  ·  ✂️ قصّ  ·  🗜️ ضغط\n\n"
    "\n"
    "▶️ يوتيوب   🎵 تيك توك   📸 إنستغرام\n"
    "📘 فيسبوك   𝕏 إكس   🎥 Vimeo\n"
    "🎧 SoundCloud   🟣 Twitch   🟠 Reddit\n"
    "\n"
    "⚡ الرابط المكرر يرجع فورًا من الذاكرة البرقية.\n"
    "🔒 روابط عامة فقط — لا كلمة مرور ولا كوكيز أبدًا.\n"
    "📦 حدّ الإرسال 49MB · المدة حتى 60 دقيقة.\n\n"
    "👇 اختر من القائمة أو الصق الرابط مباشرة:")

HELP_TEXT = (
    "❓ كيف يعمل البوت؟\n\n"
    "1️⃣ الصق رابط منشور عام (لا يحتاج أمرًا).\n"
    "2️⃣ أفحصه وأعرض بطاقة: العنوان، القناة، المدة، "
    "الجودات بأحجامها الحقيقية.\n"
    "3️⃣ اختر بضغطة واحدة، ويصلك الملف مع شريط تقدم وزر إلغاء.\n\n"
    "\n"
    "⭐ أعلى دقة   🎬 جودات محددة   📁 ملف أصلي\n"
    "🎵 MP3   🎙️ رسالة صوتية   🖼️ غلاف\n"
    "🎞️ إطارات   🎠 GIF   💬 ترجمات علنية\n"
    "✂️ قصّ من–إلى   🗜️ ضغط 25/49MB\n"
    "\n"
    "🧩 الألبوم كاملًا حتى 10 فيديوهات أو عنصر بعينه.\n"
    "⚡ الذاكرة البرقية: الرابط نفسه يصلك فورًا.\n"
    "👥 في المجموعات: امنشنّي مع الرابط أو ردّ على رسالتي.\n\n"
    "🔒 حدود صادقة: روابط عامة فقط بلا دخول أو كوكيز، "
    "البث المباشر والقوائم الطويلة مرفوضة، حد الإرسال 49MB، "
    "والمدة حتى 60 دقيقة.\n"
    "نزّل فقط ما لك حق حفظه.")


def progress_bar(percent, width=14):
    """Visual Unicode progress bar, e.g. ██████░░░░░░ 42%."""
    try:
        percent = max(0, min(100, int(percent)))
    except (TypeError, ValueError):
        percent = 0
    filled = round(width * percent / 100)
    return f"{'█' * filled}{'░' * (width - filled)} {percent}%"


def card(title, lines):
    kept = []
    for line in lines:
        line = str(line)
        if line == "" and (not kept or kept[-1] == ""):
            continue
        kept.append(line)
    while kept and kept[-1] == "":
        kept.pop()
    return f"{title}\n\n" + "\n".join(kept)


def kb(rows):
    """Inline keyboard; a data value starting with http becomes a
    URL button, anything else a callback button."""
    keyboard = []
    for row in rows:
        buttons = []
        for text, data in row:
            if isinstance(data, str) and data.startswith("http"):
                buttons.append({"text": text, "url": data})
            else:
                buttons.append({"text": text, "callback_data": data})
        keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


def main_menu_markup():
    """Elegant two-per-row main menu (Telegram buttons cannot be
    coloured; elegance comes from layout, icons and cards)."""
    return kb([
        [("🎬 تنزيل فيديو", "menu:video"),
         ("🎵 تنزيل صوت", "menu:audio")],
        [("🧩 ألبوم / كاروسيل", "menu:album"),
         ("💬 ترجمة مصاحبة", "menu:subs")],
        [("🌐 المنصات المدعومة", "menu:platforms"),
         ("❓ المساعدة", "menu:help")],
        [("📊 إحصاءاتي", "menu:stats"),
         ("⚙️ الإعدادات والحدود", "menu:limits")],
    ])


def back_home_markup():
    return kb([[("🔙 رجوع", "menu:home"),
                ("🏠 الرئيسية", "menu:home")]])


SECTION_CARDS = {
    "video": ("🎬 تنزيل فيديو", [
        "الصق رابط الفيديو العام الآن، وسأعرض بطاقة الجودات "
        "والأحجام الحقيقية.",
        "⭐ أعلى دقة بضغطة واحدة، أو اختر "
        "جودة بعينها، أو ملفًا أصليًا كمستند.",
        "", "👇 الصق الرابط هنا مباشرة."]),
    "audio": ("🎵 تنزيل صوت", [
        "الصق رابط المقطع العام، ثم اختر من البطاقة:",
        "🎵 MP3 بجودة 192k أو 320k",
        "🎙️ رسالة صوتية OGG تصل كفويس نوت",
        "", "👇 الصق الرابط هنا مباشرة."]),
    "album": ("🧩 ألبوم / كاروسيل", [
        "الصق رابط الألبوم أو الكاروسيل العام، وسأعرض:",
        "🧩 الألبوم كاملًا حتى 10 فيديوهات دفعة واحدة",
        "🎬 أو اختيار عنصر واحد بعينه",
        "", "👇 الصق الرابط هنا مباشرة."]),
    "subs": ("💬 ترجمة مصاحبة", [
        "الصق رابط الفيديو العام، ثم اضغط «الترجمات» في البطاقة.",
        "💬 تصلك الترجمات العربية/الإنجليزية المنشورة علنًا "
        "كملفات جاهزة، إن وُجدت.",
        "", "👇 الصق الرابط هنا مباشرة."]),
    "platforms": ("🌐 المنصات المدعومة", [
        "▶️ يوتيوب والشورتس",
        "🎵 تيك توك",
        "📸 إنستغرام (ريلز ومنشورات عامة)",
        "📘 فيسبوك العام",
        "𝕏 إكس",
        "🎥 Vimeo · 📺 Dailymotion",
        "🎧 SoundCloud · 🟣 Twitch clips · 🟠 Reddit",
        "", "🔒 روابط عامة فقط — لا حسابات خاصة ولا تسجيل دخول."]),
    "limits": ("⚙️ الإعدادات والحدود", [
        "📦 حدّ إرسال تيليجرام للبوتات: 49MB",
        "⏱️ مدة المقطع: حتى 60 دقيقة",
        "🧩 الألبوم: حتى 10 فيديوهات",
        "⚡ طابور متوازٍ عادل مع زر إلغاء وشريط تقدم",
        "🔒 بلا كوكيز ولا كلمة مرور ولا محتوى خاص أبدًا",
        "", "نزّل فقط ما لك حق حفظه."]),
}



PLATFORM_ICONS = {
    "youtube": "▶️", "tiktok": "🎵", "instagram": "📸",
    "facebook": "📘", "x": "𝕏", "vimeo": "🎥",
    "dailymotion": "📺", "soundcloud": "🎧", "twitch": "🟣",
    "reddit": "🟠",
}

KIND_ICONS = {
    "story": "🔥", "highlight": "❄️", "reel": "🎬", "post": "🖼️",
    "album": "🧩", "video": "🎬", "audio": "🎵", "profile": "👤",
    "playlist": "📋", "live": "🔴", "clip": "🎬", "other": "🔗",
}


def search_lines(link, info=None):
    """«نتيجة البحث» lines detected from the URL itself, enriched
    with probed uploader/duration when available. Nothing invented:
    account shown only when the URL (or probe) carries it."""
    icon = PLATFORM_ICONS.get(link.get("platform"), "🌐")
    lines = [f"{icon} المنصة: {link['platform_ar']}"]
    username = link.get("username")
    if not username and info and info.get("uploader"):
        username = info["uploader"][:60]
    if username:
        shown = username if username.startswith(("r/", "@")) \
            else f"@{username}"
        # LRI/PDI isolates keep @name LTR inside the Arabic line.
        lines.append(f"👤 الحساب: \u2066{shown}\u2069")
    kind_ar = link.get("kind_ar") or "محتوى"
    if info and info.get("is_album"):
        kind_ar = "ألبوم/كاروسيل"
    lines.append(f"{KIND_ICONS.get(link.get('kind'), '🔗')} "
                 f"النوع: {kind_ar}")
    return lines


class HarisDownloadBot:
    def __init__(self, token, admin_id=None, store=None, queue=None):
        self.token = token
        self.admin_id = admin_id
        data_dir = os.environ.get("DATA_DIR", "./data")
        self.store = store or dl.Store(
            os.path.join(data_dir, "haris-download.sqlite"))
        self.queue = queue or dl.FairQueue()
        self.sessions = {}
        self.link_sessions = {}     # sid -> pending account-card link
        self.clip_states = {}       # (chat_id, user_id) -> sid
        self.pending_retry = {}     # sid -> option
        self.bot_id = None
        self.username = None
        self.webhook_secret = None
        self._admin_last_notify = 0.0

    # ---------------------------------------------------------- API
    def tg(self, method, **params):
        """JSON Bot API call with flood (429) retry. Token never logged."""
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        body = json.dumps(params).encode("utf-8")
        last = None
        for attempt in range(6):
            req = urllib.request.Request(
                url, data=body,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=70) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    raise RuntimeError(
                        f"telegram HTTP {exc.code}") from exc
            if data.get("ok"):
                return data.get("result")
            wait = dl.retry_after_seconds(data)
            if wait is not None and attempt < 5:
                last = data
                time.sleep(min(wait, 120))
                continue
            raise RuntimeError(
                f"telegram {method} failed: "
                f"{data.get('description', 'unknown')}")
        raise RuntimeError(f"telegram {method} flood-limited: "
                           f"{(last or {}).get('description', '')}")

    def send(self, chat_id, text, markup=None, reply_to=None):
        params = {"chat_id": chat_id, "text": text[:4096]}
        if markup:
            params["reply_markup"] = markup
        if reply_to:
            params["reply_to_message_id"] = reply_to
        return self.tg("sendMessage", **params)

    def edit(self, chat_id, message_id, text, markup=None):
        if not message_id:
            return None
        params = {"chat_id": chat_id, "message_id": message_id,
                  "text": text[:4096]}
        if markup:
            params["reply_markup"] = markup
        try:
            return self.tg("editMessageText", **params)
        except RuntimeError as exc:
            if "not modified" in str(exc):
                return None
            raise

    def answer_callback(self, callback_id, text=None, alert=False):
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text[:200]
            params["show_alert"] = alert
        try:
            self.tg("answerCallbackQuery", **params)
        except Exception:
            pass

    def notify_admin(self, text):
        if not self.admin_id:
            return
        now = time.time()
        if now - self._admin_last_notify < 3600:
            return
        self._admin_last_notify = now
        try:
            self.send(self.admin_id, f"⚠️ بوت التنزيل: {text}"[:1000])
        except Exception:
            pass

    # ---------------------------------------------------------- gating
    def unavailable_text(self):
        if not dl.enabled():
            return ("📥 التنزيل موقوف حاليًا بمفتاح الإيقاف "
                    "(DOWNLOAD_ENABLED=0).")
        ok, detail = dl.engine_available()
        if not ok:
            return f"📥 محرك التنزيل غير جاهز على الخادم ({detail})."
        return None

    def daily_limit_hit(self, user_id):
        if self.admin_id and user_id == self.admin_id:
            return False
        return self.store.user_today(user_id) >= DAILY_MAX

    def addressed_in_group(self, message):
        """Groups: only when mentioned or replying to the bot."""
        text = message.get("text") or ""
        if self.username and \
                f"@{self.username}".lower() in text.lower():
            return True
        for ent in message.get("entities") or []:
            if ent.get("type") == "mention":
                frag = text[ent.get("offset", 0):
                            ent.get("offset", 0) + ent.get("length", 0)]
                if self.username and \
                        frag.lower() == f"@{self.username}".lower():
                    return True
        reply = message.get("reply_to_message") or {}
        sender = reply.get("from") or {}
        return bool(self.bot_id and sender.get("id") == self.bot_id)

    # ---------------------------------------------------------- updates
    def handle_update(self, update):
        try:
            if "message" in update:
                self.handle_message(update["message"])
            elif "callback_query" in update:
                self.handle_callback(update["callback_query"])
            elif "inline_query" in update:
                self.handle_inline(update["inline_query"])
        except Exception as exc:
            print("update error:", type(exc).__name__, exc)
            self.notify_admin(f"خطأ في معالجة تحديث: "
                              f"{type(exc).__name__}")

    def handle_message(self, message):
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        user = message.get("from") or {}
        user_id = user.get("id")
        text = (message.get("text") or "").strip()
        if not chat_id or not user_id or user.get("is_bot"):
            return
        is_group = chat.get("type") in ("group", "supergroup")
        if is_group and not self.addressed_in_group(message):
            return
        command = text.split()[0].split("@")[0].lower() if text else ""
        if command in ("/start", "/menu"):
            self.send(chat_id, START_TEXT, main_menu_markup())
            return
        if command == "/help":
            self.send(chat_id, HELP_TEXT, back_home_markup())
            return
        if command == "/stats":
            self.send_stats(chat_id, user_id)
            return
        if command == "/selftest":
            if not self.admin_id or user_id != self.admin_id:
                self.send(chat_id, "🔒 الفحص الذاتي للأدمن فقط.")
                return
            status = self.send(chat_id, card("🧪 الفحص الذاتي", [
                "⏳ جارٍ الفحص… أفحص وأنزّل فعليًا من شبكة "
                "الخادم: ريلز إنستغرام، ستوري، تيك توك، "
                "يوتيوب. سأحدّث هذه البطاقة مع كل منصة."]))
            threading.Thread(
                target=self.selftest_job,
                args=(chat_id, (status or {}).get("message_id")),
                daemon=True).start()
            return
        # Clip range awaited for this user?
        state_key = (chat_id, user_id)
        sid = self.clip_states.get(state_key)
        if sid and not dl.extract_first_url(text):
            self.clip_states.pop(state_key, None)
            session = self.sessions.get(sid)
            if not session:
                self.send(chat_id, "⌛ انتهت صلاحية البطاقة — أرسل "
                                   "الرابط من جديد.")
                return
            try:
                session["clip"] = dl.parse_clip(text)
            except dl.LinkRefused as exc:
                self.clip_states[state_key] = sid
                self.send(chat_id, f"❌ {exc}")
                return
            card_text, markup = self.options_card(sid, session)
            self.send(chat_id, card_text, markup)
            return
        if dl.extract_first_url(text):
            self.start_link(chat_id, user_id, text,
                            reply_to=message.get("message_id"))
            return
        if not is_group:
            self.send(chat_id,
                      card("📥 بوت هاريس للتنزيل", [
                          "الصق رابطًا عامًا واحدًا من:",
                          f"🌐 {dl.PLATFORM_LIST_AR}",
                          "", "أو اختر قسمًا من القائمة 👇"]),
                      main_menu_markup())

    def selftest_job(self, chat_id, status_id=None):
        done = []

        def entry_line(entry):
            label = entry.get("label") or entry["platform"]
            if entry.get("download") == "ok":
                return (f"✅ {label}: نزّل وأُرسل إليك "
                        f"{dl.dims_text(entry)} · "
                        f"{dl.fmt_size(entry['file_bytes'])}")
            if entry.get("probe") == "ok":
                return (f"⚠️ {label}: فحص ناجح، "
                        f"تنزيل: {entry.get('download')}")
            return (f"❌ {label}: "
                    f"{entry.get('error', '')[:160]}")

        def progress(index, total, label, entry):
            if entry is not None:
                done.append(entry_line(entry))
                text = card("🧪 الفحص الذاتي", done + [
                    "", f"⏳ اكتمل {len(done)} من {total}…"])
            else:
                text = card("🧪 الفحص الذاتي", done + [
                    "", f"⏳ جارٍ فحص {label} "
                    f"({index + 1}/{total})…"])
            try:
                if status_id:
                    self.edit(chat_id, status_id, text)
            except Exception:
                pass

        try:
            result = dl.selftest(progress=progress, keep_files=True)
        except Exception as exc:
            text = card("🧪 الفحص الذاتي",
                        done + [f"❌ {type(exc).__name__}"])
            if status_id:
                self.edit(chat_id, status_id, text, main_menu_markup())
            else:
                self.send(chat_id, text, main_menu_markup())
            return
        # Send every downloaded file to the admin chat itself —
        # a selftest that only reports sizes is no proof.
        send_errors = {}
        for entry in result["results"]:
            path = entry.get("path")
            if entry.get("download") != "ok" or not path:
                continue
            meta = entry.get("meta") or {}
            label = entry.get("label") or entry["platform"]
            caption = (
                f"🧪 فحص ذاتي — {label}\n"
                f"🎬 {dl.dims_text(entry)} · "
                f"📦 {dl.fmt_size(entry['file_bytes'])}"
                + (f"\n📥 {meta['title'][:100]}"
                   if meta.get("title") else ""))
            try:
                dl.send_file(self.token, chat_id, path,
                             meta.get("send_kind") or "video",
                             caption=caption,
                             duration=meta.get("duration"))
            except Exception as exc:
                send_errors[label] = str(exc)[:160]
            finally:
                dl.cleanup_workdir(entry.get("workdir"))
        lines = [f"yt-dlp {result['yt_dlp']}"]
        for entry in result["results"]:
            label = entry.get("label") or entry["platform"]
            if label in send_errors:
                lines.append(
                    f"⚠️ {label}: نزّل "
                    f"{dl.fmt_size(entry['file_bytes'])} لكن فشل "
                    f"الإرسال: {send_errors[label]}")
            else:
                lines.append(entry_line(entry))
        text = card("🧪 نتيجة الفحص الذاتي", lines)
        if status_id:
            self.edit(chat_id, status_id, text, main_menu_markup())
        else:
            self.send(chat_id, text, main_menu_markup())

    def send_stats(self, chat_id, user_id):
        if not self.admin_id or user_id != self.admin_id:
            used = self.store.user_today(user_id)
            self.send(chat_id, card("📊 إحصاءاتي", [
                f"⬇️ تنزيلاتك اليوم: {used} من {DAILY_MAX}",
                f"🎯 المتبقي اليوم: {max(0, DAILY_MAX - used)}",
                "", "⚡ الرابط المكرر يرجع فورًا من الذاكرة."]),
                back_home_markup())
            return
        s = self.store.stats()
        q = self.queue.snapshot()
        self.send(chat_id, card("📊 إحصاءات بوت التنزيل", [
            f"🔗 طلبات روابط: {s['requests']}",
            f"✅ تنزيلات مكتملة: {s['downloads']}",
            f"⚡ إصابات الذاكرة البرقية: {s['cache_hits']}",
            f"❌ أخطاء/رفض: {s['failures']}",
            f"📦 حجم مرسل: {dl.fmt_size(s['bytes_sent'])}",
            f"🗄️ عناصر في الذاكرة: {s['cache_entries']}",
                        f"⏳ الطابور: يعمل {q['running']} · ينتظر "
            f"{q['pending']} · عمال {q['workers']}"]),
            back_home_markup())

    # ---------------------------------------------------------- link flow
    def start_link(self, chat_id, user_id, raw, reply_to=None):
        unavailable = self.unavailable_text()
        if unavailable:
            self.send(chat_id, unavailable)
            return
        try:
            link = dl.validate_url(raw)
        except dl.LinkRefused as exc:
            self.send(chat_id, f"❌ {exc}")
            return
        if self.daily_limit_hit(user_id):
            self.send(chat_id,
                      f"⏳ وصلت حدّك اليومي العادل ({DAILY_MAX} "
                      "تنزيلًا) حتى يبقى البوت سريعًا للجميع — "
                      "جرّب غدًا.")
            return
        self.store.bump("requests")
        # Instagram story/highlight/profile: account search card with
        # contextual buttons first; probing starts on button press.
        if link["platform"] == "instagram" and link.get("kind") in (
                "story", "highlight", "profile"):
            sid = uuid.uuid4().hex[:8]
            self.link_sessions[sid] = {
                "chat_id": chat_id, "user_id": user_id,
                "link": link, "created": time.time()}
            text, markup = self.account_card(sid, link)
            self.send(chat_id, text, markup, reply_to=reply_to)
            return
        # Everything else: instant «نتيجة البحث» card from the URL,
        # then the deep probe edits it into the download card.
        status = self.send(
            chat_id,
            card("🔎 نتيجة البحث", search_lines(link) + [
                "⏳ جارٍ فحص الرابط وجلب الجودات "
                "والأحجام الحقيقية…", progress_bar(10)]),
            reply_to=reply_to)
        self.enqueue_probe(chat_id, user_id, link,
                           (status or {}).get("message_id"))

    def account_card(self, sid, link, note=None):
        """Instagram account search card (story/highlight/profile)."""
        lines = search_lines(link)
        if note:
            lines += ["", note]
        lines += ["", "اختر ما تود تحميله 👇"]
        rows = [
            [("🔥 الستوريات", f"ig:{sid}:stories")],
            [("❄️ الهايلايت", f"ig:{sid}:highlight"),
             ("📸 معلومات المستخدم", f"ig:{sid}:info")],
            [("🎬 الريلز", f"ig:{sid}:reels"),
             ("🖼️ المنشورات", f"ig:{sid}:posts")],
            [("🏠 الرئيسية", "menu:home"),
             ("❌ إغلاق", f"ig:{sid}:close")],
        ]
        return card("🔎 نتيجة البحث", lines), kb(rows)

    def enqueue_probe(self, chat_id, user_id, link, status_id, link_sid=None):
        def job(job_obj):
            self.probe_job(chat_id, user_id, link, status_id, job_obj, link_sid=link_sid)

        job_obj, position = self.queue.enqueue(user_id, job, "probe")
        if job_obj is None:
            self.edit(chat_id, status_id,
                      self.queue_full_text(position))
            return
        self.attach_cancel(
            chat_id, status_id, job_obj, position,
            card("🔎 نتيجة البحث", search_lines(link) + [
                "⏳ جارٍ فحص الرابط…", progress_bar(10)]))

    def queue_full_text(self, reason):
        if reason == "per_user":
            return (f"⏳ عندك {dl.PER_USER_MAX} طلبات قيد التنفيذ أو "
                    "الانتظار أصلًا — انتظر اكتمال أحدها حتى يبقى "
                    "التوزيع عادلًا.")
        return "⏳ الطابور ممتلئ الآن — جرّب بعد قليل."

    def attach_cancel(self, chat_id, status_id, job_obj, position,
                      label):
        text = label
        if position:
            text += f"\n⏳ دورك في الطابور: {position}"
        try:
            self.edit(chat_id, status_id, text,
                      kb([[("🛑 إلغاء الطلب",
                            f"cancel:{job_obj.id}")]]))
        except Exception:
            pass

    def edit_probe_failure(self, chat_id, user_id, link, status_id,
                           reason, link_sid=None):
        """Failure keeps contextual buttons — never the main menu
        in place of the link's own actions."""
        if link["platform"] == "instagram" and link.get("kind") in (
                "story", "highlight", "profile"):
            sid = link_sid
            if not sid or sid not in self.link_sessions:
                sid = uuid.uuid4().hex[:8]
                self.link_sessions[sid] = {
                    "chat_id": chat_id, "user_id": user_id,
                    "link": link, "created": time.time()}
            text, markup = self.account_card(sid, link, note=reason)
            self.edit(chat_id, status_id, text, markup)
            return
        sid = uuid.uuid4().hex[:8]
        self.link_sessions[sid] = {
            "chat_id": chat_id, "user_id": user_id,
            "link": link, "created": time.time()}
        self.edit(chat_id, status_id,
                  card("🔎 نتيجة البحث", search_lines(link) + [
                      "", reason, "", "اختر ما تود تحميله 👇"]),
                  kb([[("🔁 إعادة الفحص", f"reprobe:{sid}")],
                      [("🏠 الرئيسية", "menu:home")]]))

    def probe_job(self, chat_id, user_id, link, status_id, job_obj, link_sid=None):
        try:
            info = dl.probe(link["url"], link["platform"])
        except dl.LinkRefused as exc:
            self.store.bump("failures")
            reason = str(exc)
            if link.get("kind") in ("story", "highlight") and \
                    "تسجيل دخول" in reason:
                reason = ("🔒 إنستغرام صدّ هذا الستوري بجدار "
                          "تسجيل الدخول، وبوتي لا يسجّل دخولًا "
                          "ولا يستخدم كوكيز — فلا أستطيع جلبه. "
                          "جرّب رابط ريلز أو منشور عام.")
            self.edit_probe_failure(chat_id, user_id, link, status_id,
                                    reason, link_sid)
            return
        except Exception as exc:
            self.store.bump("failures")
            print("probe error:", type(exc).__name__, exc)
            self.edit_probe_failure(
                chat_id, user_id, link, status_id,
                dl.friendly_error(exc, link["platform_ar"]), link_sid)
            self.notify_admin(f"فشل فحص رابط {link['platform_ar']}: "
                              f"{type(exc).__name__}")
            return
        if job_obj.cancel_event.is_set():
            self.edit(chat_id, status_id, "🛑 أُلغي الطلب.")
            return
        cutoff = time.time() - SESSION_TTL
        for old in [k for k, v in self.sessions.items()
                    if v["created"] < cutoff]:
            self.sessions.pop(old, None)
        sid = uuid.uuid4().hex[:8]
        session = {
            "chat_id": chat_id, "user_id": user_id, "link": link,
            "info": info, "options": dl.quality_options(info),
            "clip": None, "created": time.time(),
        }
        self.sessions[sid] = session
        text, markup = self.options_card(sid, session)
        self.edit(chat_id, status_id, text, markup)

    # ---------------------------------------------------------- card
    def options_card(self, sid, session):
        info, link = session["info"], session["link"]
        lines = search_lines(link, info)
        lines.append(f"🎬 {info['title'][:120]}")
        if info.get("duration"):
            lines.append(f"⏱️ المدة: {dl.fmt_duration(info['duration'])}")
        lines += ["اختر ما تود تحميله 👇"]
        rows = []
        if info.get("is_album"):
            lines += ["",
                      f"🧩 ألبوم/كاروسيل: {info['entry_count']} "
                      "فيديوهات — نزّلها كلها كألبوم واحد أو "
                      "اختر عنصرًا بعينه:"]
            rows.append([(f"🧩 الألبوم كاملًا "
                          f"({info['entry_count']} فيديوهات)",
                          f"dl:{sid}:album")])
            item_row = []
            for i in range(info["entry_count"]):
                item_row.append((f"🎬 {i + 1}", f"dl:{sid}:item{i}"))
                if len(item_row) == 5:
                    rows.append(item_row)
                    item_row = []
            if item_row:
                rows.append(item_row)
            rows.append([("🖼️ صورة الغلاف", f"dl:{sid}:thumb"),
                         ("💬 الترجمات", f"dl:{sid}:subs")])
            rows.append([("🏠 الرئيسية", "menu:home"),
                         ("❌ إغلاق البطاقة", f"dl:{sid}:close")])
            return card("🔎 نتيجة البحث", lines), kb(rows)
        if session.get("clip"):
            start, end = session["clip"]
            lines.append(f"✂️ القصّ مفعّل: {dl.fmt_duration(start)}–"
                         f"{dl.fmt_duration(end)} — يُطبَّق على "
                         "اختيارك التالي.")
        if session["options"]:
            highest = session["options"][0]
            dims = (f"{highest['width']}×{highest['height']}"
                    if highest.get("width")
                    else f"{highest['height']}p")
            lines += ["", "🎚️ الجودات والأحجام الحقيقية من بيانات "
                      "الرابط نفسه:",
                      f"⭐ أعلى دقة متاحة: {dims} — "
                      f"{dl.fmt_size(highest['size'])}"]
            if highest.get("fits", True):
                rows.append([(
                    f"⭐ أعلى دقة ({dims} — "
                    f"{dl.fmt_size(highest['size'])})",
                    f"dl:{sid}:best")])
            else:
                rows.append([(
                    f"⭐ أعلى دقة + ضغط ذكي ({dims} — "
                    f"الأصلي {dl.fmt_size(highest['size'])})",
                    f"dl:{sid}:bestcomp")])
            quality = [(opt["label"], f"dl:{sid}:q{i}")
                       for i, opt in enumerate(session["options"])]
            for i in range(0, len(quality), 2):
                rows.append(quality[i:i + 2])
            rows.append([("📁 ملف أصلي كمستند", f"dl:{sid}:file")])
        else:
            lines += ["", "لا توجد بثوث فيديو معلنة لهذا الرابط — "
                      "جرّب الصوت أو الغلاف:"]
        rows.append([("🎵 MP3 ‏192k", f"dl:{sid}:mp3_192"),
                     ("🎵 MP3 ‏320k", f"dl:{sid}:mp3_320")])
        rows.append([("🎙️ رسالة صوتية", f"dl:{sid}:ogg"),
                     ("🖼️ صورة الغلاف", f"dl:{sid}:thumb")])
        rows.append([("🎞️ إطارات", f"dl:{sid}:frames"),
                     ("🎠 GIF قصير", f"dl:{sid}:gif")])
        rows.append([("💬 الترجمات", f"dl:{sid}:subs"),
                     ("✂️ قصّ من–إلى", f"dl:{sid}:clip")])
        rows.append([("🗜️ ضغط أقل من 25MB", f"dl:{sid}:comp25"),
                     ("🗜️ ضغط أقل من 49MB", f"dl:{sid}:comp49")])
        rows.append([("🏠 الرئيسية", "menu:home"),
                     ("❌ إغلاق البطاقة", f"dl:{sid}:close")])
        return card("🔎 نتيجة البحث", lines), kb(rows)

    # ---------------------------------------------------------- callbacks
    def handle_callback(self, callback):
        data = callback.get("data") or ""
        user_id = (callback.get("from") or {}).get("id")
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        callback_id = callback.get("id")
        message_id = message.get("message_id")
        if data.startswith("menu:"):
            section = data.split(":", 1)[1]
            self.answer_callback(callback_id)
            if section == "home":
                self.edit(chat_id, message_id, START_TEXT,
                          main_menu_markup())
            elif section == "help":
                self.edit(chat_id, message_id, HELP_TEXT,
                          back_home_markup())
            elif section == "stats":
                self.send_stats(chat_id, user_id)
            elif section in SECTION_CARDS:
                title, lines = SECTION_CARDS[section]
                self.edit(chat_id, message_id, card(title, lines),
                          back_home_markup())
            return
        if data.startswith("retry:"):
            sid = data.split(":", 1)[1]
            session = self.sessions.get(sid)
            option = self.pending_retry.get(sid)
            if not session or session["chat_id"] != chat_id \
                    or session["user_id"] != user_id or not option:
                self.answer_callback(
                    callback_id,
                    "⌛ انتهت صلاحية البطاقة — أرسل الرابط من جديد.",
                    alert=True)
                return
            self.answer_callback(callback_id, "🔁 إعادة المحاولة…")
            self.enqueue_download(chat_id, user_id, session, option,
                                  sid=sid)
            return
        if data.startswith("cancel:"):
            job_id = data.split(":", 1)[1]
            is_admin = self.admin_id and user_id == self.admin_id
            ok = self.queue.cancel(
                job_id, None if is_admin else user_id)
            self.answer_callback(
                callback_id,
                "🛑 أُلغي الطلب." if ok else
                "الطلب انتهى أو ليس طلبك.")
            return
        if data.startswith("reprobe:"):
            sid = data.split(":", 1)[1]
            pending = self.link_sessions.get(sid)
            if not pending or pending["chat_id"] != chat_id \
                    or pending["user_id"] != user_id:
                self.answer_callback(
                    callback_id,
                    "⌛ انتهت صلاحية البطاقة — أرسل الرابط من جديد.",
                    alert=True)
                return
            self.answer_callback(callback_id, "🔁 إعادة الفحص…")
            link = pending["link"]
            self.edit(chat_id, message_id,
                      card("🔎 نتيجة البحث", search_lines(link) + [
                          "", "⏳ جارٍ فحص الرابط…",
                          progress_bar(10)]))
            self.enqueue_probe(chat_id, user_id, link, message_id,
                               link_sid=sid)
            return
        if data.startswith("ig:"):
            parts = data.split(":")
            if len(parts) != 3:
                self.answer_callback(callback_id)
                return
            sid, action = parts[1], parts[2]
            pending = self.link_sessions.get(sid)
            if not pending or pending["chat_id"] != chat_id:
                self.answer_callback(
                    callback_id,
                    "⌛ انتهت صلاحية البطاقة — أرسل الرابط من جديد.",
                    alert=True)
                return
            if pending["user_id"] != user_id:
                self.answer_callback(
                    callback_id, "هذه البطاقة لصاحب الرابط فقط.",
                    alert=True)
                return
            self.answer_callback(callback_id)
            link = pending["link"]
            username = link.get("username")
            account_url = link.get("account_url") or (
                f"https://www.instagram.com/{username}/"
                if username else "https://www.instagram.com/")
            back_rows = [[("🔙 رجوع للبطاقة", f"ig:{sid}:back"),
                          ("🏠 الرئيسية", "menu:home")]]
            if action == "close":
                self.link_sessions.pop(sid, None)
                self.edit(chat_id, message_id,
                          card("❌ أُغلقت البطاقة",
                               ["الصق رابطًا جديدًا متى شئت 👇"]),
                          main_menu_markup())
            elif action == "back":
                text, markup = self.account_card(sid, link)
                self.edit(chat_id, message_id, text, markup)
            elif action == "stories":
                # Real public attempt; a login wall gets an honest
                # short card from probe_job, never a workaround.
                story_link = dict(link)
                if link.get("kind") == "profile" and username:
                    story_link["url"] = (
                        "https://www.instagram.com/stories/"
                        f"{username}/")
                    story_link["kind"] = "story"
                    story_link["kind_ar"] = "ستوري"
                self.edit(chat_id, message_id,
                          card("🔎 نتيجة البحث",
                               search_lines(story_link) + [
                                                                      "⏳ أحاول جلب الستوري العام…",
                                   progress_bar(10)]))
                self.enqueue_probe(chat_id, user_id, story_link,
                                   message_id, link_sid=sid)
            elif action == "highlight":
                if link.get("kind") == "highlight":
                    self.edit(chat_id, message_id,
                              card("🔎 نتيجة البحث",
                                   search_lines(link) + [
                                                                              "⏳ أحاول جلب الهايلايت العام…",
                                       progress_bar(10)]))
                    self.enqueue_probe(chat_id, user_id, link,
                                       message_id, link_sid=sid)
                else:
                    self.edit(chat_id, message_id,
                              card("❄️ الهايلايت", [
                                  "الهايلايت يُجلب من رابطه المباشر "
                                  "فقط — افتح الحساب، اضغط "
                                  "الهايلايت، وانسخ رابطه وأرسله "
                                  "لي هنا.",
                                  "", "بلا تسجيل دخول ولا كوكيز، "
                                  "كما دائمًا."]),
                              kb([[("📸 فتح الحساب", account_url)]] +
                                 back_rows))
            elif action == "info":
                lines = search_lines(link) + [DIVIDER]
                if username:
                    lines.append(f"🔗 instagram.com/{username}")
                lines += ["", "هذه كل المعلومات العامة القابلة "
                          "للقياس من الرابط نفسه — لا أختلق "
                          "أرقام متابعين ولا أجلب ما خلف جدار "
                          "الدخول."]
                self.edit(chat_id, message_id,
                          card("📸 معلومات المستخدم", lines),
                          kb([[("📸 فتح الحساب في إنستغرام",
                                account_url)]] + back_rows))
            elif action in ("reels", "posts"):
                label = "الريلز" if action == "reels" else "المنشورات"
                icon = "🎬" if action == "reels" else "🖼️"
                target = account_url + (
                    "reels/" if action == "reels" else "")
                self.edit(chat_id, message_id,
                          card(f"{icon} {label}", [
                              f"لا أجلب قائمة {label} الحساب بلا "
                              "تسجيل دخول — افتحها في إنستغرام، "
                              f"ثم انسخ رابط أي {'ريلز' if action == 'reels' else 'منشور'} "
                              "بعينه وأرسله لي، وسأنزّله فورًا "
                              "بجوداته الحقيقية."]),
                          kb([[(f"{icon} فتح {label} الحساب",
                                target)]] + back_rows))
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "dl":
            self.answer_callback(callback_id)
            return
        sid, action = parts[1], parts[2]
        session = self.sessions.get(sid)
        if not session or session["chat_id"] != chat_id:
            self.answer_callback(
                callback_id,
                "⌛ انتهت صلاحية البطاقة — أرسل الرابط من جديد.",
                alert=True)
            return
        if session["user_id"] != user_id:
            self.answer_callback(
                callback_id, "هذه البطاقة لصاحب الرابط فقط.",
                alert=True)
            return
        self.answer_callback(callback_id)
        if action == "close":
            self.sessions.pop(sid, None)
            self.edit(chat_id, message.get("message_id"),
                      card("❌ أُغلقت البطاقة",
                           ["الصق رابطًا جديدًا متى شئت 👇"]),
                      main_menu_markup())
            return
        if action == "clip":
            self.clip_states[(chat_id, user_id)] = sid
            self.send(chat_id, card("✂️ قصّ من–إلى", [
                "أرسل مدى القصّ بصيغة بداية-نهاية:",
                "مثال: 2:10-2:40",
                "",
                "ثم اختر الجودة أو MP3 أو GIF أو الضغط "
                "من البطاقة التالية."]), back_home_markup())
            return
        option = self.action_option(session, action)
        if option is None:
            self.send(chat_id, "❌ اختيار غير معروف — أعد إرسال "
                               "الرابط.")
            return
        # Oversize quality: never enqueue a send that must fail.
        if option.get("kind") in ("video", "file") \
                and option.get("size") \
                and option["size"] > dl.MAX_SEND_BYTES:
            self.offer_oversize_alternatives(chat_id, sid, session,
                                             option)
            return
        self.enqueue_download(chat_id, user_id, session, option,
                              sid=sid)

    def action_option(self, session, action):
        options = session["options"]
        option = None
        if action == "best":
            best = dl.best_fitting_option(options) or (
                options[0] if options else None)
            if best:
                option = {"kind": "video", "height": best["height"],
                          "size": best["size"]}
        elif action == "bestcomp":
            highest = options[0] if options else {}
            option = {"kind": "compress", "target_mb": 49,
                      "height": highest.get("height") or 1080,
                      "size": highest.get("size")}
        elif action.startswith("q") and action[1:].isdigit():
            idx = int(action[1:])
            if idx < len(options):
                option = {"kind": "video",
                          "height": options[idx]["height"],
                          "size": options[idx]["size"]}
        elif action == "file":
            best = options[0] if options else {}
            option = {"kind": "file", "height": best.get("height"),
                      "size": best.get("size")}
        elif action in ("mp3_192", "mp3_320"):
            option = {"kind": "mp3", "bitrate": int(action[4:])}
        elif action == "ogg":
            option = {"kind": "ogg"}
        elif action == "thumb":
            option = {"kind": "thumb"}
        elif action == "frames":
            option = {"kind": "frames"}
        elif action == "gif":
            option = {"kind": "gif"}
        elif action == "subs":
            option = {"kind": "subs"}
        elif action in ("comp25", "comp49"):
            option = {"kind": "compress",
                      "target_mb": 25 if action == "comp25" else 49,
                      "height": (options[0]["height"]
                                 if options else 1080)}
        elif action == "album":
            option = {"kind": "album"}
        elif action.startswith("item") and action[4:].isdigit():
            idx = int(action[4:])
            if idx < session["info"].get("entry_count", 0):
                option = {"kind": "video", "height": 1080,
                          "playlist_item": idx + 1}
        if option is None:
            return None
        if session.get("clip") and option["kind"] not in (
                "thumb", "subs", "album"):
            option["clip"] = session["clip"]
        option["duration"] = session["info"].get("duration")
        return option

    def offer_oversize_alternatives(self, chat_id, sid, session,
                                    option):
        lower = dl.oversize_alternatives(session["options"],
                                         option.get("height"))
        rows = []
        text = card("📦 جودة أكبر من حدّ الإرسال", [
            f"حجم هذه الجودة التقريبي: {dl.fmt_size(option['size'])}",
            f"حدّ إرسال تيليجرام للبوتات: {dl.MAX_SEND_MB:.0f}MB",
            "لن أرسل ما سيفشل — اختر بديلًا أنيقًا 👇"])
        if lower:
            idx = session["options"].index(lower)
            rows.append([(f"🎬 جودة أقل تناسب الإرسال "
                          f"({lower['height']}p — "
                          f"{dl.fmt_size(lower['size'])})",
                          f"dl:{sid}:q{idx}")])
        rows.append([("🗜️ ضغط ذكي لأقل من 49MB",
                      f"dl:{sid}:comp49"),
                     ("🗜️ ضغط لأقل من 25MB", f"dl:{sid}:comp25")])
        rows.append([("🏠 الرئيسية", "menu:home")])
        self.send(chat_id, text, kb(rows))

    # ---------------------------------------------------------- download
    def enqueue_download(self, chat_id, user_id, session, option,
                         sid=None):
        unavailable = self.unavailable_text()
        if unavailable:
            self.send(chat_id, unavailable)
            return
        if self.daily_limit_hit(user_id):
            self.send(chat_id,
                      f"⏳ وصلت حدّك اليومي العادل ({DAILY_MAX} "
                      "تنزيلًا) — جرّب غدًا.")
            return
        link = session["link"]
        key = dl.cache_key(link["url"], dl.option_signature(option))
        cached = self.store.cache_get(key)
        if cached and self.resend_cached(chat_id, cached, session, key):
            self.store.bump("cache_hits")
            self.send(chat_id, card("⚡ من الذاكرة البرقية", [
                "أُرسل فورًا دون إعادة تنزيل."]), main_menu_markup())
            return
        status = self.send(chat_id, card("⬇️ جارٍ التنزيل",
                                [progress_bar(0)]))
        status_id = (status or {}).get("message_id")

        def job(job_obj):
            self.download_job(chat_id, user_id, session, option, key,
                              status_id, job_obj, sid=sid)

        job_obj, position = self.queue.enqueue(
            user_id, job, option.get("kind", "video"))
        if job_obj is None:
            self.edit(chat_id, status_id,
                      self.queue_full_text(position))
            return
        self.attach_cancel(
            chat_id, status_id, job_obj, position,
            card("⬇️ جارٍ التنزيل", [progress_bar(0)]))

    def resend_cached(self, chat_id, cached, session, key=None):
        """Instant resend from the file_id cache. False = stale id."""
        kind = cached["kind"]
        ids = dl.cached_ids(cached)
        if not ids:
            return False
        caption = (f"⚡ من الذاكرة البرقية — "
                   f"{session['info']['title'][:100]}")
        try:
            if kind in ("video_album", "photo_album", "documents"):
                media_type = {"video_album": "video",
                              "photo_album": "photo",
                              "documents": "document"}[kind]
                media = [{"type": media_type, "media": fid}
                         for fid in ids]
                if media:
                    media[0]["caption"] = caption[:1024]
                self.tg("sendMediaGroup", chat_id=chat_id,
                        media=media)
            else:
                method, field = {
                    "video": ("sendVideo", "video"),
                    "file": ("sendDocument", "document"),
                    "mp3": ("sendAudio", "audio"),
                    "voice": ("sendVoice", "voice"),
                    "thumb": ("sendPhoto", "photo"),
                    "animation": ("sendAnimation", "animation"),
                }.get(kind, ("sendDocument", "document"))
                self.tg(method, chat_id=chat_id,
                        **{field: ids[0], "caption": caption[:1024]})
            return True
        except Exception:
            if key:
                self.store.cache_drop(key)  # stale file_id
            return False

    def download_job(self, chat_id, user_id, session, option, key,
                     status_id, job_obj, sid=None):
        link = session["link"]
        workdir = dl.make_workdir()
        last_percent = {"value": -1}

        def progress(percent):
            if percent != last_percent["value"]:
                last_percent["value"] = percent
                try:
                    self.edit(
                        chat_id, status_id,
                        card("⬇️ جارٍ التنزيل",
                             [progress_bar(percent),
                              "⏳ لحظات ويصلك الملف…"]),
                        kb([[("🛑 إلغاء الطلب",
                              f"cancel:{job_obj.id}")]]))
                except Exception:
                    pass

        try:
            if option.get("kind") == "album":
                paths, meta = dl.download_album(
                    link["url"], link["platform"], workdir,
                    cancel_event=job_obj.cancel_event,
                    progress_cb=progress)
            else:
                paths, meta = dl.download_media(
                    link["url"], link["platform"], option, workdir,
                    cancel_event=job_obj.cancel_event,
                    progress_cb=progress)
            if job_obj.cancel_event.is_set():
                raise dl.JobCancelled()
            caption = dl.build_caption(
                meta, link["platform_ar"], clip=option.get("clip"))
            send_kind = meta["send_kind"]
            self.edit(chat_id, status_id,
                      card("⬆️ جارٍ الإرسال",
                           [progress_bar(100)]))
            if send_kind == "video_album":
                result = dl.send_media_group(
                    self.token, chat_id, paths, "video", caption)
                file_ids = dl.extract_group_file_ids(result, "video")
            elif send_kind == "photo_album":
                result = dl.send_media_group(
                    self.token, chat_id, paths, "photo", caption)
                file_ids = dl.extract_group_file_ids(result, "photo")
            elif send_kind == "documents":
                result = dl.send_media_group(
                    self.token, chat_id, paths, "document", caption)
                file_ids = dl.extract_group_file_ids(result,
                                                     "document")
            else:
                result = dl.send_file(
                    self.token, chat_id, paths, send_kind,
                    caption=caption, title=meta.get("title"),
                    duration=meta.get("duration"))
                file_ids = dl.extract_file_id(result, send_kind)
            self.store.cache_put(key, file_ids, send_kind,
                                 meta.get("title"))
            self.store.bump("downloads")
            self.store.bump("bytes_sent", int(meta.get("size") or 0))
            self.store.user_bump(user_id)
            dims = (f"{meta['width']}×{meta['height']}"
                    if meta.get("width") and meta.get("height")
                    else "")
            self.edit(chat_id, status_id,
                      card("✅ تم بنجاح", [
                          (f"🎬 الدقة: {dims} · الحجم: "
                           f"{dl.fmt_size(meta.get('size'))}"
                           if dims else
                           f"📦 الحجم: {dl.fmt_size(meta.get('size'))}"),
                          "⚡ الرابط نفسه بالاختيار نفسه سيصلك "
                          "فورًا من الذاكرة البرقية في المرة القادمة.",
                          "", "الصق رابطًا آخر أو اختر من القائمة 👇"]),
                      main_menu_markup())
        except dl.JobCancelled:
            self.edit(chat_id, status_id,
                      card("🛑 أُلغي التنزيل",
                           ["الصق رابطًا جديدًا متى شئت 👇"]),
                      main_menu_markup())
        except dl.LinkRefused as exc:
            self.store.bump("failures")
            self.edit(chat_id, status_id,
                      card("❌ تعذّر التنزيل", [str(exc)]),
                      main_menu_markup())
        except Exception as exc:
            self.store.bump("failures")
            print("download error:", type(exc).__name__, exc)
            if sid:
                self.pending_retry[sid] = option
            rows = []
            if sid:
                rows.append([("🔁 إعادة المحاولة", f"retry:{sid}")])
            rows.append([("🏠 الرئيسية", "menu:home")])
            self.edit(chat_id, status_id,
                      card("❌ تعذّر إتمام التنزيل", [
                          "جرّب جودة أقل أو أعد المحاولة بعد قليل."]),
                      kb(rows))
            self.notify_admin(f"فشل تنزيل {link['platform_ar']}: "
                              f"{type(exc).__name__}")
        finally:
            dl.cleanup_workdir(workdir)

    # ---------------------------------------------------------- inline
    def handle_inline(self, query):
        """Inline mode: cached video instantly, else an honest card
        inviting the user into the bot (a fresh download cannot run
        inside an inline query)."""
        query_id = query.get("id")
        text = query.get("query") or ""
        results = []
        url = dl.extract_first_url(text)
        if url:
            try:
                link = dl.validate_url(url)
            except dl.LinkRefused:
                link = None
            if link:
                for height in (None, 1080, 720, 480, 360):
                    option = {"kind": "video", "height": height}
                    key = dl.cache_key(
                        link["url"], dl.option_signature(option))
                    cached = self.store.cache_get(key)
                    ids = dl.cached_ids(cached) if cached else []
                    if ids and cached["kind"] == "video":
                        results.append({
                            "type": "video",
                            "id": uuid.uuid4().hex[:16],
                            "video_file_id": ids[0],
                            "title": (cached.get("title")
                                      or "فيديو من الذاكرة")[:64],
                            "caption": "⚡ من ذاكرة بوت هاريس "
                                       "للتنزيل",
                        })
                        break
        if not results:
            bot_link = f"https://t.me/{self.username}" \
                if self.username else "https://t.me"
            results.append({
                "type": "article",
                "id": uuid.uuid4().hex[:16],
                "title": "📥 نزّل هذا الرابط في بوت هاريس",
                "description": "الصق الرابط داخل البوت لاختيار "
                               "الجودة والصوت والقصّ",
                "input_message_content": {
                    "message_text": "📥 لنزّل هذا المقطع افتح بوت "
                                    f"هاريس للتنزيل والصق الرابط:\n"
                                    f"{bot_link}"},
                "reply_markup": {"inline_keyboard": [[{
                    "text": "📥 فتح البوت", "url": bot_link}]]},
            })
        try:
            self.tg("answerInlineQuery", inline_query_id=query_id,
                    results=results, cache_time=0, is_personal=True)
        except Exception as exc:
            print("inline error:", type(exc).__name__)


# ---------------------------------------------------------------- runtime
def start_health_server(bot, port):
    """Tiny health endpoint so Render web service stays checkable."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path.split("?")[0] != "/telegram" or \
                    not bot.webhook_secret or \
                    self.headers.get(
                        "X-Telegram-Bot-Api-Secret-Token") != \
                    bot.webhook_secret:
                self.send_response(403)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                update = json.loads(
                    self.rfile.read(length).decode("utf-8"))
            except Exception:
                self.send_response(400)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            threading.Thread(target=bot.handle_update,
                             args=(update,), daemon=True).start()

        def do_GET(self):
            if self.path.split("?")[0] == "/selftest":
                body = json.dumps(dl.selftest(),
                                  ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.split("?")[0] in ("/", "/health"):
                body = json.dumps({
                    "ok": True,
                    "bot": bot.username,
                    "queue": bot.queue.snapshot(),
                    "downloads_enabled": dl.enabled(),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever,
                              name="health", daemon=True)
    thread.start()
    return server


def poll_forever(bot):
    offset = None
    backoff = 1
    while True:
        try:
            params = {"timeout": 30,
                      "allowed_updates": ["message",
                                          "callback_query",
                                          "inline_query"]}
            if offset is not None:
                params["offset"] = offset
            updates = bot.tg("getUpdates", **params) or []
            backoff = 1
            for update in updates:
                offset = update["update_id"] + 1
                bot.handle_update(update)
        except Exception as exc:
            print("poll error:", type(exc).__name__, exc)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print("BOT_TOKEN غير مضبوط — ضع توكن البوت في متغيرات بيئة "
              "Render بنفسك، ولا ترسله في أي محادثة.",
              file=sys.stderr)
        return 2
    admin_raw = os.environ.get("ADMIN_ID", "").strip()
    admin_id = int(admin_raw) if admin_raw.isdigit() else None
    bot = HarisDownloadBot(token, admin_id=admin_id)
    me = bot.tg("getMe")
    bot.bot_id = me.get("id")
    bot.username = me.get("username")
    port = int(os.environ.get("PORT", "10000"))
    external = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if external:
        # Webhook mode: each Telegram message wakes the sleeping
        # free service; polling alone stays silent while it sleeps.
        bot.webhook_secret = hashlib.sha256(
            token.encode()).hexdigest()[:32]
        start_health_server(bot, port)
        bot.tg("setWebhook", url=f"{external}/telegram",
               secret_token=bot.webhook_secret,
               allowed_updates=["message", "callback_query",
                                "inline_query"],
               drop_pending_updates=False)
        print(f"haris-download-bot @{bot.username} webhook "
              f"(health on :{port}, workers={dl.MAX_PARALLEL}, "
              f"enabled={dl.enabled()})", flush=True)
        threading.Event().wait()
        return 0
    try:
        bot.tg("deleteWebhook", drop_pending_updates=False)
    except Exception:
        pass
    start_health_server(bot, port)
    print(f"haris-download-bot @{bot.username} polling "
          f"(health on :{port}, workers={dl.MAX_PARALLEL}, "
          f"enabled={dl.enabled()})", flush=True)
    poll_forever(bot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
