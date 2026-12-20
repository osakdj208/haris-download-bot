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

START_TEXT = (
    "📥 أهلًا بك في بوت هاريس للتنزيل\n\n"
    "الصق رابطًا عامًا واحدًا وسأعرض لك الجودات والأحجام الحقيقية "
    "قبل أي تنزيل، ثم تختار: أفضل جودة، فيديو، ملف أصلي، MP3، "
    "رسالة صوتية، صورة غلاف، إطارات، GIF، ترجمات، قصّ من–إلى، "
    "أو ضغط ذكي.\n\n"
    f"المنصات: {dl.PLATFORM_LIST_AR}.\n"
    "الألبوم/الكاروسيل يصلك كاملًا حتى 10 فيديوهات، والرابط "
    "المكرر يرجع فورًا من الذاكرة البرقية.\n\n"
    "روابط عامة فقط: لا حسابات خاصة، ولا أطلب كلمة مرور أو كوكيز "
    "أبدًا. حدّ الإرسال 49MB ومدة المقطع حتى 60 دقيقة.\n"
    "في المجموعات: امنشنّي مع الرابط أو ردّ على رسالتي.\n"
    "اكتب /help للتفاصيل.")

HELP_TEXT = (
    "📥 كيف يعمل البوت؟\n\n"
    "1) الصق رابط منشور عام (لا يحتاج أمرًا).\n"
    "2) أفحص الرابط وأعرض بطاقة: العنوان، القناة، المدة، "
    "الجودات بأحجامها الحقيقية.\n"
    "3) اختر بضغطة واحدة، ويصلك الملف مع تقدم التنزيل وزر إلغاء.\n\n"
    "الأزرار: ⭐ أفضل جودة تناسب حد الإرسال، 🎬 جودات محددة، "
    "📁 ملف أصلي، 🎵 MP3، 🎙️ رسالة صوتية OGG، 🖼️ غلاف، "
    "🎞️ إطارات، 🎠 GIF قصير (أول 10 ثوانٍ أو قصّك)، "
    "💬 ترجمات عربية/إنجليزية إن نُشرت علنًا، ✂️ قصّ من–إلى، "
    "🗜️ ضغط لأقل من 25 أو 49MB.\n\n"
    "الألبومات: زر «الألبوم كاملًا» أو اختر عنصرًا بعينه.\n"
    "الذاكرة البرقية: الرابط نفسه بالاختيار نفسه يصلك فورًا.\n"
    "الوضع المضمّن: اكتب اسم البوت ثم الرابط في أي محادثة؛ "
    "إن كان الفيديو في الذاكرة أرسلته فورًا.\n\n"
    "حدود صادقة: روابط عامة فقط بلا تسجيل دخول أو كوكيز، "
    "البث المباشر والقوائم الطويلة مرفوضة، حد الإرسال 49MB "
    "(حد تيليجرام للبوتات 50MB)، والمدة حتى 60 دقيقة.\n"
    "نزّل فقط ما لك حق حفظه.")


def kb(rows):
    return {"inline_keyboard": [
        [{"text": text, "callback_data": data} for text, data in row]
        for row in rows]}


class HarisDownloadBot:
    def __init__(self, token, admin_id=None, store=None, queue=None):
        self.token = token
        self.admin_id = admin_id
        data_dir = os.environ.get("DATA_DIR", "./data")
        self.store = store or dl.Store(
            os.path.join(data_dir, "haris-download.sqlite"))
        self.queue = queue or dl.FairQueue()
        self.sessions = {}
        self.clip_states = {}       # (chat_id, user_id) -> sid
        self.bot_id = None
        self.username = None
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
        if command in ("/start", "/help"):
            self.send(chat_id,
                      START_TEXT if command == "/start" else HELP_TEXT)
            return
        if command == "/stats":
            self.send_stats(chat_id, user_id)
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
                      "📥 الصق رابطًا عامًا واحدًا من: "
                      f"{dl.PLATFORM_LIST_AR}.\n"
                      "أو اكتب /help لشرح الأزرار.")

    def send_stats(self, chat_id, user_id):
        if not self.admin_id or user_id != self.admin_id:
            self.send(chat_id, "📊 الإحصاءات للأدمن فقط.")
            return
        s = self.store.stats()
        q = self.queue.snapshot()
        self.send(chat_id, (
            "📊 إحصاءات بوت التنزيل\n"
            f"طلبات روابط: {s['requests']}\n"
            f"تنزيلات مكتملة: {s['downloads']}\n"
            f"إصابات الذاكرة البرقية: {s['cache_hits']}\n"
            f"أخطاء/رفض: {s['failures']}\n"
            f"حجم مرسل: {dl.fmt_size(s['bytes_sent'])}\n"
            f"عناصر في الذاكرة: {s['cache_entries']}\n"
            f"الطابور الآن: يعمل {q['running']} · ينتظر "
            f"{q['pending']} · عمال {q['workers']}"))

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
        status = self.send(
            chat_id,
            f"🔎 جارٍ فحص رابط {link['platform_ar']} وجلب الجودات "
            "والأحجام الحقيقية…",
            reply_to=reply_to)
        status_id = (status or {}).get("message_id")

        def job(job_obj):
            self.probe_job(chat_id, user_id, link, status_id, job_obj)

        job_obj, position = self.queue.enqueue(user_id, job, "probe")
        if job_obj is None:
            self.edit(chat_id, status_id, self.queue_full_text(position))
            return
        self.attach_cancel(chat_id, status_id, job_obj, position,
                           f"🔎 فحص رابط {link['platform_ar']}…")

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

    def probe_job(self, chat_id, user_id, link, status_id, job_obj):
        try:
            info = dl.probe(link["url"], link["platform"])
        except dl.LinkRefused as exc:
            self.store.bump("failures")
            self.edit(chat_id, status_id, str(exc))
            return
        except Exception as exc:
            self.store.bump("failures")
            print("probe error:", type(exc).__name__, exc)
            self.edit(chat_id, status_id,
                      dl.friendly_error(exc, link["platform_ar"]))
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
        lines = [f"📥 {link['platform_ar']} — {info['title'][:120]}"]
        meta = []
        if info.get("uploader"):
            meta.append(f"👤 {info['uploader'][:60]}")
        if info.get("duration"):
            meta.append(f"⏱️ {dl.fmt_duration(info['duration'])}")
        if meta:
            lines.append(" · ".join(meta))
        rows = []
        if info.get("is_album"):
            lines.append(
                f"🧩 ألبوم/كاروسيل: {info['entry_count']} فيديوهات — "
                "نزّلها كلها كألبوم واحد أو اختر عنصرًا بعينه:")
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
            return "\n".join(lines), kb(rows)
        if session.get("clip"):
            start, end = session["clip"]
            lines.append(f"✂️ القصّ مفعّل: {dl.fmt_duration(start)}–"
                         f"{dl.fmt_duration(end)} — يُطبَّق على "
                         "اختيارك التالي.")
        if session["options"]:
            best = dl.best_fitting_option(session["options"])
            lines.append("اختر الجودة (أحجام من بيانات الرابط نفسه، "
                         "والدمج بلا إعادة ضغط):")
            if best:
                rows.append([(
                    f"⭐ أفضل جودة تناسب الإرسال "
                    f"({best['height']}p — {dl.fmt_size(best['size'])})",
                    f"dl:{sid}:best")])
            for i, opt in enumerate(session["options"]):
                rows.append([(opt["label"], f"dl:{sid}:q{i}")])
            rows.append([("📁 ملف أصلي (أعلى جودة كمستند)",
                          f"dl:{sid}:file")])
        else:
            lines.append("لا توجد بثوث فيديو معلنة لهذا الرابط — "
                         "جرّب الصوت أو الغلاف:")
        rows.append([("🎵 MP3 ‏192k", f"dl:{sid}:mp3_192"),
                     ("🎵 MP3 ‏320k", f"dl:{sid}:mp3_320"),
                     ("🎙️ رسالة صوتية", f"dl:{sid}:ogg")])
        rows.append([("🖼️ صورة الغلاف", f"dl:{sid}:thumb"),
                     ("🎞️ إطارات", f"dl:{sid}:frames"),
                     ("🎠 GIF قصير", f"dl:{sid}:gif")])
        rows.append([("💬 الترجمات", f"dl:{sid}:subs"),
                     ("✂️ قصّ من–إلى", f"dl:{sid}:clip")])
        rows.append([("🗜️ ضغط لأقل من 25MB", f"dl:{sid}:comp25"),
                     ("🗜️ ضغط لأقل من 49MB", f"dl:{sid}:comp49")])
        return "\n".join(lines), kb(rows)

    # ---------------------------------------------------------- callbacks
    def handle_callback(self, callback):
        data = callback.get("data") or ""
        user_id = (callback.get("from") or {}).get("id")
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        callback_id = callback.get("id")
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
        if action == "clip":
            self.clip_states[(chat_id, user_id)] = sid
            self.send(chat_id,
                      "✂️ أرسل مدى القصّ بصيغة بداية-نهاية، "
                      "مثال: 2:10-2:40\nثم اختر الجودة أو MP3 أو "
                      "GIF أو الضغط من البطاقة التالية.")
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
        self.enqueue_download(chat_id, user_id, session, option)

    def action_option(self, session, action):
        options = session["options"]
        option = None
        if action == "best":
            best = dl.best_fitting_option(options)
            if best:
                option = {"kind": "video", "height": best["height"],
                          "size": best["size"]}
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
                      "height": 1080}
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
        text = (f"📦 هذه الجودة حجمها التقريبي "
                f"{dl.fmt_size(option['size'])}، أكبر من حدّ إرسال "
                f"تيليجرام للبوتات ({dl.MAX_SEND_MB:.0f}MB)، فلن "
                "أرسل ما سيفشل. اختر بديلًا:")
        if lower:
            idx = session["options"].index(lower)
            rows.append([(f"🎬 جودة أقل تناسب الإرسال "
                          f"({lower['height']}p — "
                          f"{dl.fmt_size(lower['size'])})",
                          f"dl:{sid}:q{idx}")])
        rows.append([("🗜️ ضغط ذكي لأقل من 49MB",
                      f"dl:{sid}:comp49"),
                     ("🗜️ ضغط لأقل من 25MB", f"dl:{sid}:comp25")])
        self.send(chat_id, text, kb(rows))

    # ---------------------------------------------------------- download
    def enqueue_download(self, chat_id, user_id, session, option):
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
            self.send(chat_id, "⚡ أُرسل فورًا من الذاكرة البرقية "
                               "دون إعادة تنزيل.")
            return
        status = self.send(chat_id, "⬇️ جارٍ تجهيز التنزيل…")
        status_id = (status or {}).get("message_id")

        def job(job_obj):
            self.download_job(chat_id, user_id, session, option, key,
                              status_id, job_obj)

        job_obj, position = self.queue.enqueue(
            user_id, job, option.get("kind", "video"))
        if job_obj is None:
            self.edit(chat_id, status_id,
                      self.queue_full_text(position))
            return
        self.attach_cancel(chat_id, status_id, job_obj, position,
                           "⬇️ جارٍ التنزيل بأعلى جودة متاحة…")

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
                     status_id, job_obj):
        link = session["link"]
        workdir = dl.make_workdir()
        last_percent = {"value": -1}

        def progress(percent):
            if percent != last_percent["value"]:
                last_percent["value"] = percent
                try:
                    self.edit(
                        chat_id, status_id,
                        f"⬇️ جارٍ التنزيل… {percent}%",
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
            self.edit(chat_id, status_id, "⬆️ جارٍ الإرسال…")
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
            self.edit(chat_id, status_id,
                      "✅ تم. الرابط نفسه بالاختيار نفسه سيصلك فورًا "
                      "من الذاكرة البرقية في المرة القادمة.")
        except dl.JobCancelled:
            self.edit(chat_id, status_id, "🛑 أُلغي التنزيل.")
        except dl.LinkRefused as exc:
            self.store.bump("failures")
            self.edit(chat_id, status_id, str(exc))
        except Exception as exc:
            self.store.bump("failures")
            print("download error:", type(exc).__name__, exc)
            self.edit(chat_id, status_id,
                      "❌ تعذّر إتمام التنزيل أو الإرسال الآن — جرّب "
                      "جودة أقل أو أعد المحاولة بعد قليل.")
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
        def do_GET(self):
            if self.path.split("?")[0] in ("/", "/health"):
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
    try:
        bot.tg("deleteWebhook", drop_pending_updates=False)
    except Exception:
        pass
    port = int(os.environ.get("PORT", "10000"))
    start_health_server(bot, port)
    print(f"haris-download-bot @{bot.username} polling "
          f"(health on :{port}, workers={dl.MAX_PARALLEL}, "
          f"enabled={dl.enabled()})")
    poll_forever(bot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
