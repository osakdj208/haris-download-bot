import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot as bot_mod
import downloader as dl

MB = 1024 * 1024


class FakeBot(bot_mod.HarisDownloadBot):
    """Bot with captured Telegram calls; no network."""

    def __init__(self, td, admin_id=999):
        store = dl.Store(os.path.join(td, "db.sqlite"))
        super().__init__("TESTTOKEN", admin_id=admin_id, store=store)
        self.bot_id = 555
        self.username = "HarisDownloadBot"
        self.calls = []
        self._msg_id = 100

    def tg(self, method, **params):
        self.calls.append((method, params))
        self._msg_id += 1
        return {"message_id": self._msg_id}

    def sent_texts(self):
        return [p.get("text", "") for m, p in self.calls
                if m == "sendMessage"]

    def last_markup_buttons(self):
        for method, params in reversed(self.calls):
            markup = params.get("reply_markup") or {}
            rows = markup.get("inline_keyboard")
            if rows:
                return [b for row in rows for b in row]
        return []


def make_session(bot, album=False):
    info = {
        "title": "مقطع تجريبي", "uploader": "قناة", "duration": 100,
        "formats": [], "thumbnails": [], "thumbnail": None,
        "entries": [{"id": str(i)} for i in range(3)] if album else [],
        "entry_count": 3 if album else 1, "is_album": album,
    }
    session = {
        "chat_id": 10, "user_id": 42,
        "link": {"url": "https://youtu.be/abc", "platform": "youtube",
                 "platform_ar": "يوتيوب", "host": "youtu.be"},
        "info": info,
        "options": [
            {"height": 1080, "width": 1920, "size": 80 * MB,
             "fits": False, "label": "🎬 1920×1080 — 80.0MB ⚠️"},
            {"height": 720, "width": 1280, "size": 30 * MB,
             "fits": True, "label": "🎬 1280×720 — 30.0MB"},
        ] if not album else [],
        "clip": None, "created": 0,
    }
    bot.sessions["sid1"] = session
    return session


def callback(data, user_id=42, chat_id=10):
    return {"id": "cb1", "data": data, "from": {"id": user_id},
            "message": {"chat": {"id": chat_id}, "message_id": 7}}


class TestBotFlow(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.bot = FakeBot(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_start_and_help_arabic(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "/start", "message_id": 1})
        self.assertIn("بوت هاريس للتنزيل", self.bot.sent_texts()[-1])
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "/help", "message_id": 2})
        self.assertIn("الذاكرة البرقية", self.bot.sent_texts()[-1])

    def test_group_gating(self):
        base = {"chat": {"id": -5, "type": "supergroup"},
                "from": {"id": 42}, "message_id": 1}
        # no mention -> silence
        self.bot.handle_message(
            {**base, "text": "https://youtu.be/abc"})
        self.assertEqual(self.bot.calls, [])
        # mention -> handled (probe enqueued; status sent)
        started = []
        self.bot.start_link = lambda *a, **k: started.append(a)
        self.bot.handle_message(
            {**base, "text": "@HarisDownloadBot https://youtu.be/abc"})
        self.assertEqual(len(started), 1)
        # reply to bot -> handled
        self.bot.handle_message({
            **base, "text": "https://youtu.be/abc",
            "reply_to_message": {"from": {"id": 555}}})
        self.assertEqual(len(started), 2)

    def test_card_buttons_complete(self):
        session = make_session(self.bot)
        text, markup = self.bot.options_card("sid1", session)
        buttons = [b["text"] for row in markup["inline_keyboard"]
                   for b in row]
        joined = " ".join(buttons)
        for needle in ("أعلى دقة", "MP3", "رسالة صوتية", "الغلاف",
                       "إطارات", "GIF", "الترجمات", "قصّ", "ضغط",
                       "ملف أصلي"):
            self.assertIn(needle, joined)
        self.assertIn("مقطع تجريبي", text)

    def test_album_card_items(self):
        session = make_session(self.bot, album=True)
        text, markup = self.bot.options_card("sid1", session)
        datas = [b["callback_data"]
                 for row in markup["inline_keyboard"] for b in row]
        self.assertIn("dl:sid1:album", datas)
        self.assertIn("dl:sid1:item0", datas)
        self.assertIn("dl:sid1:item2", datas)
        self.assertIn("3 فيديوهات", text)

    def test_callback_ownership(self):
        make_session(self.bot)
        enqueued = []
        self.bot.enqueue_download = \
            lambda *a, **k: enqueued.append(a)
        self.bot.handle_callback(callback("dl:sid1:best",
                                          user_id=777))
        self.assertEqual(enqueued, [])
        self.bot.handle_callback(callback("dl:sid1:best"))
        self.assertEqual(len(enqueued), 1)
        option = enqueued[0][3]
        self.assertEqual(option["height"], 720)   # best FITTING

    def test_oversize_quality_offers_alternatives(self):
        make_session(self.bot)
        enqueued = []
        self.bot.enqueue_download = \
            lambda *a, **k: enqueued.append(a)
        self.bot.handle_callback(callback("dl:sid1:q0"))  # 1080/80MB
        self.assertEqual(enqueued, [])
        buttons = self.bot.last_markup_buttons()
        datas = [b["callback_data"] for b in buttons]
        self.assertIn("dl:sid1:q1", datas)        # lower quality
        self.assertIn("dl:sid1:comp49", datas)    # smart compress
        self.assertIn("أكبر من حدّ الإرسال", self.bot.sent_texts()[-1])

    def test_cache_hit_resends_instantly(self):
        session = make_session(self.bot)
        option = {"kind": "video", "height": 720}
        key = dl.cache_key(session["link"]["url"],
                           dl.option_signature(option))
        self.bot.store.cache_put(key, "cachedfile", "video", "عنوان")
        self.bot.enqueue_download(10, 42, session, option)
        methods = [m for m, _ in self.bot.calls]
        self.assertIn("sendVideo", methods)
        self.assertEqual(self.bot.store.counter("cache_hits"), 1)

    def test_clip_state_flow(self):
        session = make_session(self.bot)
        self.bot.handle_callback(callback("dl:sid1:clip"))
        self.assertIn((10, 42), self.bot.clip_states)
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "0:10-0:40",
            "message_id": 3})
        self.assertEqual(session["clip"], (10, 40))
        option = self.bot.action_option(session, "gif")
        self.assertEqual(option["clip"], (10, 40))

    def test_stats_admin_only(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "/stats", "message_id": 1})
        self.assertIn("إحصاءاتي", self.bot.sent_texts()[-1])
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 999}, "text": "/stats", "message_id": 2})
        self.assertIn("إحصاءات بوت التنزيل", self.bot.sent_texts()[-1])

    def test_daily_limit(self):
        for _ in range(bot_mod.DAILY_MAX):
            self.bot.store.user_bump(42)
        self.assertTrue(self.bot.daily_limit_hit(42))
        self.assertFalse(self.bot.daily_limit_hit(999))  # admin

    def test_inline_cached_and_fallback(self):
        session = make_session(self.bot)
        option = {"kind": "video", "height": 720}
        key = dl.cache_key(session["link"]["url"],
                           dl.option_signature(option))
        self.bot.store.cache_put(key, "inlinefile", "video", "عنوان")
        self.bot.handle_inline(
            {"id": "iq1", "query": "https://youtu.be/abc"})
        method, params = self.bot.calls[-1]
        self.assertEqual(method, "answerInlineQuery")
        self.assertEqual(params["results"][0]["type"], "video")
        self.assertEqual(params["results"][0]["video_file_id"],
                         "inlinefile")
        self.bot.handle_inline(
            {"id": "iq2", "query": "https://youtu.be/unknown"})
        method, params = self.bot.calls[-1]
        self.assertEqual(params["results"][0]["type"], "article")

    def test_bad_link_refused_in_flow(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42},
            "text": "https://evil.example.com/video",
            "message_id": 1})
        self.assertIn("خارج المنصات", self.bot.sent_texts()[-1])

    def test_main_menu_grid_and_sections(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "/start", "message_id": 1})
        self.assertNotIn("✦", self.bot.sent_texts()[-1])
        for frame_char in "╔╗╚╝═":
            self.assertNotIn(frame_char, self.bot.sent_texts()[-1])
            self.assertNotIn(frame_char, bot_mod.card("عنوان", ["نص"]))
        markup = self.bot.calls[-1][1]["reply_markup"]
        rows = markup["inline_keyboard"]
        self.assertTrue(all(len(r) == 2 for r in rows))
        datas = [b["callback_data"] for r in rows for b in r]
        for needle in ("menu:video", "menu:audio", "menu:album",
                       "menu:subs", "menu:platforms", "menu:help",
                       "menu:stats", "menu:limits"):
            self.assertIn(needle, datas)
        # section card with back/home, then home again
        self.bot.handle_callback(callback("menu:platforms"))
        edited = [p for m, p in self.bot.calls
                  if m == "editMessageText"][-1]
        self.assertIn("المنصات المدعومة", edited["text"])
        datas = [b["callback_data"]
                 for r in edited["reply_markup"]["inline_keyboard"]
                 for b in r]
        self.assertIn("menu:home", datas)
        self.bot.handle_callback(callback("menu:home"))
        edited = [p for m, p in self.bot.calls
                  if m == "editMessageText"][-1]
        self.assertIn("بوت هاريس للتنزيل", edited["text"])

    def test_progress_bar_and_card_grid(self):
        self.assertEqual(bot_mod.progress_bar(0).count("█"), 0)
        self.assertIn("50%", bot_mod.progress_bar(50))
        self.assertEqual(bot_mod.progress_bar(100).count("░"), 0)
        self.assertIn("100%", bot_mod.progress_bar(250))
        session = make_session(self.bot)
        text, markup = self.bot.options_card("sid1", session)
        self.assertIn("نتيجة البحث", text)
        self.assertIn("اختر ما تود تحميله", text)
        self.assertIn("المنصة: يوتيوب", text)
        self.assertTrue(all(len(r) <= 2
                            for r in markup["inline_keyboard"]))
        datas = [b["callback_data"]
                 for r in markup["inline_keyboard"] for b in r]
        self.assertIn("menu:home", datas)
        self.assertIn("dl:sid1:close", datas)

    def test_instagram_story_search_card_and_buttons(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42},
            "text": "https://www.instagram.com/stories/lie3/123",
            "message_id": 1})
        text = self.bot.sent_texts()[-1]
        self.assertIn("نتيجة البحث", text)
        self.assertIn("المنصة: إنستغرام", text)
        self.assertIn("الحساب: \u2066@lie3\u2069", text)
        self.assertIn("النوع: ستوري", text)
        self.assertIn("اختر ما تود تحميله", text)
        buttons = self.bot.last_markup_buttons()
        labels = [b["text"] for b in buttons]
        for needle in ("🔥 الستوريات", "❄️ الهايلايت",
                       "📸 معلومات المستخدم", "🎬 الريلز",
                       "🖼️ المنشورات"):
            self.assertIn(needle, labels)
        # stories button attempts a real probe of the story link
        probed = []
        self.bot.enqueue_probe = \
            lambda *a, **k: probed.append(a)
        sid = next(iter(self.bot.link_sessions))
        self.bot.handle_callback(callback(f"ig:{sid}:stories"))
        self.assertEqual(len(probed), 1)
        self.assertEqual(probed[0][2]["kind"], "story")
        # user info: measured facts + open-account URL button only
        self.bot.handle_callback(callback(f"ig:{sid}:info"))
        edited = [p for m, p in self.bot.calls
                  if m == "editMessageText"][-1]
        self.assertIn("@lie3", edited["text"])
        urls = [b.get("url") for row in
                edited["reply_markup"]["inline_keyboard"]
                for b in row]
        self.assertIn("https://www.instagram.com/lie3/", urls)
        # reels: honest card + open reels URL
        self.bot.handle_callback(callback(f"ig:{sid}:reels"))
        edited = [p for m, p in self.bot.calls
                  if m == "editMessageText"][-1]
        self.assertIn("لا أجلب قائمة", edited["text"])
        urls = [b.get("url") for row in
                edited["reply_markup"]["inline_keyboard"]
                for b in row]
        self.assertIn("https://www.instagram.com/lie3/reels/", urls)

    def test_search_lines_from_url(self):
        link = dl.validate_url(
            "https://www.tiktok.com/@user/video/123")
        lines = "\n".join(bot_mod.search_lines(link))
        self.assertIn("المنصة: تيك توك", lines)
        self.assertIn("الحساب: \u2066@user\u2069", lines)
        self.assertIn("النوع: فيديو", lines)

    def test_highest_quality_first_with_smart_compress(self):
        session = make_session(self.bot)  # 1080p oversize, 720 fits
        text, markup = self.bot.options_card("sid1", session)
        first = markup["inline_keyboard"][0][0]
        self.assertIn("⭐ أعلى دقة + ضغط ذكي", first["text"])
        self.assertIn("1920×1080", first["text"])
        self.assertEqual(first["callback_data"], "dl:sid1:bestcomp")
        self.assertIn("أعلى دقة متاحة: 1920×1080", text)
        self.assertNotIn("✦", text)
        option = self.bot.action_option(session, "bestcomp")
        self.assertEqual(option["kind"], "compress")
        self.assertEqual(option["height"], 1080)
        self.assertEqual(option["target_mb"], 49)

    def test_story_failure_keeps_contextual_buttons(self):
        link = dl.validate_url(
            "https://www.instagram.com/stories/x28_w/123/")
        self.bot.edit_probe_failure(10, 42, link, 7,
                                    "🔒 جدار تسجيل الدخول")
        edited = [p for m, p in self.bot.calls
                  if m == "editMessageText"][-1]
        buttons = [b["text"] for row in
                   edited["reply_markup"]["inline_keyboard"]
                   for b in row]
        joined = " ".join(buttons)
        for needle in ("الستوريات", "الهايلايت", "معلومات المستخدم",
                       "الريلز", "المنشورات"):
            self.assertIn(needle, joined)
        self.assertNotIn("تنزيل فيديو", joined)
        self.assertIn("\u2066@x28_w\u2069", edited["text"])
        self.assertNotIn("✦", edited["text"])

    def test_close_and_retry_callbacks(self):
        make_session(self.bot)
        self.bot.handle_callback(callback("dl:sid1:close"))
        self.assertNotIn("sid1", self.bot.sessions)
        make_session(self.bot)
        self.bot.pending_retry["sid1"] = {"kind": "video",
                                          "height": 720}
        enqueued = []
        self.bot.enqueue_download = \
            lambda *a, **k: enqueued.append((a, k))
        self.bot.handle_callback(callback("retry:sid1", user_id=777))
        self.assertEqual(enqueued, [])
        self.bot.handle_callback(callback("retry:sid1"))
        self.assertEqual(len(enqueued), 1)


if __name__ == "__main__":
    unittest.main()


class TestSelftestAndWebhook(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.bot = FakeBot(self.td.name, admin_id=964567764)

    def tearDown(self):
        self.td.cleanup()

    def test_selftest_admin_immediate_reply_and_progress(self):
        import time as _time
        original = dl.selftest

        def fake_selftest(progress=None, per_case_timeout=90,
                          keep_files=False):
            entry = {"platform": "tiktok", "label": "تيك توك",
                     "probe": "fail", "error": "boom"}
            if progress:
                progress(0, 1, "تيك توك", None)
                progress(0, 1, "تيك توك", entry)
            return {"yt_dlp": "test", "results": [entry]}

        dl.selftest = fake_selftest
        try:
            self.bot.handle_message({
                "chat": {"id": 10, "type": "private"},
                "from": {"id": 964567764}, "text": "/selftest",
                "message_id": 1})
            _time.sleep(0.3)
        finally:
            dl.selftest = original
        texts = self.bot.sent_texts()
        self.assertTrue(any("جارٍ الفحص" in t for t in texts))
        edits = [p.get("text", "") for m, p in self.bot.calls
                 if m == "editMessageText"]
        self.assertTrue(any("جارٍ فحص تيك توك" in t for t in edits))
        self.assertTrue(any("نتيجة الفحص الذاتي" in t and
                            "❌ تيك توك" in t for t in edits))

    def test_selftest_sends_files_no_none_dims(self):
        import os as _os
        import time as _time
        path = _os.path.join(self.td.name, "clip.mp4")
        with open(path, "wb") as fh:
            fh.write(b"x" * 2048)
        entry = {"platform": "instagram", "label": "ريلز إنستغرام",
                 "probe": "ok", "download": "ok", "path": path,
                 "workdir": self.td.name, "file_bytes": 2048,
                 "width": None, "height": None,
                 "meta": {"title": "ريلز", "send_kind": "video",
                          "duration": 12}}
        original = dl.selftest
        original_send = dl.send_file
        sent = []
        dl.selftest = lambda progress=None, per_case_timeout=90, \
            keep_files=False: {"yt_dlp": "test", "results": [entry]}
        dl.send_file = lambda token, chat_id, p, kind, caption=None, \
            duration=None: sent.append((chat_id, p, kind, caption))
        try:
            self.bot.handle_message({
                "chat": {"id": 10, "type": "private"},
                "from": {"id": 964567764}, "text": "/selftest",
                "message_id": 1})
            _time.sleep(0.3)
        finally:
            dl.selftest = original
            dl.send_file = original_send
        self.assertEqual(len(sent), 1)
        chat_id, sent_path, kind, caption = sent[0]
        self.assertEqual(chat_id, 10)
        self.assertEqual(kind, "video")
        self.assertIn("ريلز إنستغرام", caption)
        self.assertIn("الدقة غير معلنة", caption)
        self.assertNotIn("None", caption)
        edits = [p.get("text", "") for m, p in self.bot.calls
                 if m == "editMessageText"]
        self.assertTrue(any("نزّل وأُرسل إليك" in t
                            and "None" not in t for t in edits))

    def test_selftest_non_admin_refused(self):
        self.bot.handle_message({
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 42}, "text": "/selftest",
            "message_id": 1})
        self.assertTrue(any("للأدمن فقط" in t
                            for t in self.bot.sent_texts()))

    def test_selftest_case_timeout_and_progress(self):
        import time as _time
        original_cases = dl._SELFTEST_CASES
        original_case = dl._selftest_case
        dl._SELFTEST_CASES = [("slow", "بطيء",
                               "https://example.invalid/")]
        dl._selftest_case = lambda p, l, u, keep_files=False: \
            _time.sleep(2)
        dl._selftest_cache.update(at=0.0, result=None)
        events = []
        try:
            result = dl.selftest(
                progress=lambda i, t, p, e: events.append((p, e)),
                per_case_timeout=0.2)
        finally:
            dl._SELFTEST_CASES = original_cases
            dl._selftest_case = original_case
            dl._selftest_cache.update(at=0.0, result=None)
        self.assertEqual(result["results"][0]["probe"], "timeout")
        self.assertEqual(len(events), 2)
