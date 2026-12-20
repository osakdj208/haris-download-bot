import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import downloader as dl

MB = 1024 * 1024


class TestAllowlist(unittest.TestCase):
    def test_all_platforms_accepted(self):
        cases = {
            "https://www.youtube.com/watch?v=abc": "youtube",
            "https://youtu.be/abc": "youtube",
            "https://www.tiktok.com/@u/video/123": "tiktok",
            "https://vm.tiktok.com/xyz/": "tiktok",
            "https://www.instagram.com/reel/abc/": "instagram",
            "https://www.facebook.com/watch/?v=1": "facebook",
            "https://fb.watch/abc/": "facebook",
            "https://x.com/u/status/1": "x",
            "https://twitter.com/u/status/1": "x",
            "https://vimeo.com/12345": "vimeo",
            "https://www.dailymotion.com/video/x1": "dailymotion",
            "https://dai.ly/x1": "dailymotion",
            "https://soundcloud.com/artist/track": "soundcloud",
            "https://clips.twitch.tv/SomeClip": "twitch",
            "https://www.twitch.tv/u/clip/SomeClip": "twitch",
            "https://www.reddit.com/r/x/comments/1/t/": "reddit",
            "https://redd.it/abc": "reddit",
        }
        for url, platform in cases.items():
            with self.subTest(url=url):
                self.assertEqual(dl.validate_url(url)["platform"],
                                 platform)

    def test_foreign_and_lookalike_hosts_refused(self):
        for url in ("https://youtube.com.evil.com/watch?v=1",
                    "https://notyoutube.com/watch?v=1",
                    "https://evil-youtube.com/watch?v=1",
                    "https://example.com/video.mp4",
                    "https://instagram.com.attacker.io/p/1"):
            with self.subTest(url=url):
                with self.assertRaises(dl.LinkRefused):
                    dl.validate_url(url)

    def test_ssrf_shapes_refused(self):
        for url in ("http://127.0.0.1/admin",
                    "http://192.168.1.1/",
                    "http://[::1]/",
                    "https://user:pass@youtube.com/watch?v=1",
                    "https://youtube.com:8443/watch?v=1",
                    "ftp://youtube.com/file",
                    "https://localhost:10000/health"):
            with self.subTest(url=url):
                with self.assertRaises(dl.LinkRefused):
                    dl.validate_url(url)

    def test_url_extracted_from_free_text(self):
        link = dl.validate_url(
            "شوف هذا https://youtu.be/abc123؟ رائع")
        self.assertEqual(link["platform"], "youtube")
        self.assertNotIn("؟", link["url"])

    def test_classify_kind_and_username_from_url(self):
        cases = {
            "https://www.instagram.com/stories/lie3/123":
                ("story", "ستوري", "lie3"),
            "https://www.instagram.com/stories/highlights/999/":
                ("highlight", "هايلايت", None),
            "https://www.instagram.com/reel/ABC/":
                ("reel", "ريلز", None),
            "https://www.instagram.com/p/ABC/":
                ("post", "منشور", None),
            "https://www.instagram.com/tv/ABC/":
                ("video", "فيديو", None),
            "https://www.instagram.com/some.user/":
                ("profile", "حساب", "some.user"),
            "https://www.tiktok.com/@user/video/123":
                ("video", "فيديو", "user"),
            "https://www.tiktok.com/@user/photo/123":
                ("album", "ألبوم صور", "user"),
            "https://www.youtube.com/shorts/abc":
                ("reel", "شورتس", None),
            "https://www.youtube.com/@channel":
                ("profile", "قناة", "channel"),
            "https://x.com/user/status/123":
                ("post", "منشور", "user"),
            "https://www.facebook.com/reel/123":
                ("reel", "ريلز", None),
            "https://soundcloud.com/artist/track":
                ("audio", "صوت", "artist"),
            "https://soundcloud.com/artist/sets/mix":
                ("album", "ألبوم صوتي", "artist"),
            "https://www.twitch.tv/user/clip/Abc":
                ("clip", "مقطع", "user"),
            "https://www.reddit.com/r/x/comments/1/t/":
                ("post", "منشور", "r/x"),
        }
        for url, (kind, kind_ar, username) in cases.items():
            with self.subTest(url=url):
                link = dl.validate_url(url)
                self.assertEqual(link["kind"], kind)
                self.assertEqual(link["kind_ar"], kind_ar)
                self.assertEqual(link["username"], username)

    def test_extractor_allowlist_never_generic_or_lists(self):
        joined = " ".join(dl.ALLOWED_EXTRACTORS).lower()
        for banned in ("generic", "playlist", "user", "channel",
                       "search", "tab", "stream", "vod"):
            self.assertNotIn(banned, joined)


class TestParsingAndMath(unittest.TestCase):
    def test_clip_formats(self):
        self.assertEqual(dl.parse_clip("2:10-2:40"), (130, 160))
        self.assertEqual(dl.parse_clip("1:02:03 إلى 1:02:33"),
                         (3723, 3753))
        self.assertEqual(dl.parse_clip("٩٠-١٢٠"), (90, 120))

    def test_clip_refusals(self):
        for bad in ("", "2:40-2:10", "abc-def", "10", "0-99999"):
            with self.subTest(bad=bad):
                with self.assertRaises(dl.LinkRefused):
                    dl.parse_clip(bad)

    def test_compress_bitrates(self):
        v, a = dl.compress_bitrates(25, 600)
        self.assertGreaterEqual(v, 100)
        self.assertIn(a, (64, 96, 128))
        self.assertLessEqual((v + a) * 600 / 8 / 1024, 25)

    def test_canonical_strips_tracking_keeps_meaning(self):
        a = dl.canonical_url(
            "https://www.youtube.com/watch?v=abc&si=xyz&utm_source=t")
        b = dl.canonical_url("https://youtube.com/watch?v=abc")
        self.assertEqual(a, b)

    def test_cache_key_depends_on_option(self):
        url = "https://youtu.be/abc"
        k1 = dl.cache_key(url, dl.option_signature(
            {"kind": "video", "height": 720}))
        k2 = dl.cache_key(url, dl.option_signature(
            {"kind": "video", "height": 480}))
        k3 = dl.cache_key(url, dl.option_signature(
            {"kind": "video", "height": 720, "clip": (1, 5)}))
        self.assertEqual(len({k1, k2, k3}), 3)


def sample_info():
    return {
        "title": "مقطع", "duration": 100,
        "formats": [
            {"vcodec": "avc", "acodec": "none", "height": 1080,
             "width": 1920, "filesize": 80 * MB, "tbr": 6000},
            {"vcodec": "avc", "acodec": "none", "height": 720,
             "width": 1280, "filesize": 30 * MB, "tbr": 3000},
            {"vcodec": "avc", "acodec": "mp4a", "height": 720,
             "width": 1280, "filesize": 28 * MB, "tbr": 2500},
            {"vcodec": "avc", "acodec": "mp4a", "height": 360,
             "width": 640, "filesize": 10 * MB, "tbr": 800},
            {"vcodec": "none", "acodec": "mp4a", "abr": 128,
             "filesize": 2 * MB},
        ],
    }


class TestQualityLadder(unittest.TestCase):
    def test_ladder_dedupes_and_adds_audio(self):
        opts = dl.quality_options(sample_info())
        self.assertEqual([o["height"] for o in opts],
                         [1080, 720, 360])
        self.assertEqual(opts[0]["size"], 82 * MB)   # + best audio
        self.assertEqual(opts[1]["size"], 32 * MB)   # best 720 + audio

    def test_oversize_flagged_and_best_fitting(self):
        opts = dl.quality_options(sample_info())
        self.assertFalse(opts[0]["fits"])
        self.assertIn("أكبر من حد الإرسال", opts[0]["label"])
        self.assertEqual(dl.best_fitting_option(opts)["height"], 720)

    def test_oversize_alternatives(self):
        opts = dl.quality_options(sample_info())
        lower = dl.oversize_alternatives(opts, 1080)
        self.assertEqual(lower["height"], 720)
        self.assertIsNone(dl.oversize_alternatives(opts, 360))

    def test_no_video_formats_no_options(self):
        info = {"duration": 10, "formats": [
            {"vcodec": "none", "acodec": "mp3", "abr": 192}]}
        self.assertEqual(dl.quality_options(info), [])


class TestNormalizeInfo(unittest.TestCase):
    def test_album_keeps_all_entries(self):
        info = {"_type": "playlist", "title": "كاروسيل",
                "entries": [{"id": str(i), "duration": 10}
                            for i in range(4)]}
        out = dl.normalize_info(info, "https://instagram.com/p/x")
        self.assertTrue(out["is_album"])
        self.assertEqual(out["entry_count"], 4)
        self.assertEqual(out["duration"], 40)

    def test_long_list_refused(self):
        info = {"_type": "playlist",
                "entries": [{"id": str(i)} for i in range(25)]}
        with self.assertRaises(dl.LinkRefused) as ctx:
            dl.normalize_info(info, "https://youtube.com/playlist")
        self.assertIn("قائمة طويلة", str(ctx.exception))

    def test_live_refused(self):
        with self.assertRaises(dl.LinkRefused) as ctx:
            dl.normalize_info({"is_live": True, "title": "بث"},
                              "https://youtube.com/watch?v=x")
        self.assertIn("المباشرة", str(ctx.exception))

    def test_single_entry_unwrapped(self):
        info = {"_type": "playlist",
                "entries": [{"id": "1", "title": "واحد"}]}
        out = dl.normalize_info(info, "https://x.com/u/status/1")
        self.assertFalse(out["is_album"])
        self.assertEqual(out["title"], "واحد")


class TestFriendlyErrors(unittest.TestCase):
    def test_login_wall_is_honest(self):
        msg = dl.friendly_error(Exception("Login required"), "إنستغرام")
        self.assertIn("لا يسجّل دخولًا", msg)
        self.assertIn("كوكيز", msg)

    def test_drm_refused(self):
        msg = dl.friendly_error(Exception("DRM protected"))
        self.assertIn("DRM", msg)

    def test_ssl_failure_is_not_login_wall(self):
        # Regression: "API page" contains "age"; a proxy SSL failure
        # must not be reported as a login wall.
        msg = dl.friendly_error(Exception(
            "Unable to download API page: [SSL: "
            "CERTIFICATE_VERIFY_FAILED] self-signed certificate"))
        self.assertIn("مهلة الاتصال", msg)
        self.assertNotIn("تسجيل دخول", msg)

    def test_unsupported_is_list_hint(self):
        msg = dl.friendly_error(Exception("Unsupported URL"))
        self.assertIn("ليس رابط منشور", msg)


class TestDownloadOpts(unittest.TestCase):
    def test_no_credentials_ever(self):
        for kind in ("video", "mp3", "ogg", "thumb", "compress",
                     "gif", "frames", "subs"):
            opts = dl.build_download_opts(
                "youtube", {"kind": kind}, "/tmp/x")
            self.assertIsNone(opts["cookiefile"])
            self.assertIsNone(opts["cookiesfrombrowser"])
            self.assertIsNone(opts["username"])
            self.assertIsNone(opts["password"])

    def test_size_caps(self):
        video = dl.build_download_opts(
            "youtube", {"kind": "video", "height": 720}, "/tmp/x")
        self.assertEqual(video["max_filesize"], dl.MAX_SEND_BYTES)
        self.assertIn("height<=720", video["format"])
        comp = dl.build_download_opts(
            "youtube", {"kind": "compress", "target_mb": 25},
            "/tmp/x")
        self.assertEqual(comp["max_filesize"], dl.MAX_SOURCE_BYTES)
        mp3 = dl.build_download_opts(
            "youtube", {"kind": "mp3", "bitrate": 320}, "/tmp/x")
        self.assertEqual(
            mp3["postprocessors"][0]["preferredquality"], "320")

    def test_overlong_refused_before_download(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(dl.LinkRefused):
                dl.download_media(
                    "https://youtu.be/abc", "youtube",
                    {"kind": "video", "duration": 7200}, td)


class TestStore(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = dl.Store(os.path.join(self.td.name, "db.sqlite"))

    def tearDown(self):
        self.td.cleanup()

    def test_cache_roundtrip_single_and_album(self):
        self.store.cache_put("k1", "file123", "video", "عنوان")
        row = self.store.cache_get("k1")
        self.assertEqual(dl.cached_ids(row), ["file123"])
        self.store.cache_put("k2", ["a", "b", "c"], "video_album", "أ")
        self.assertEqual(
            dl.cached_ids(self.store.cache_get("k2")),
            ["a", "b", "c"])
        self.store.cache_drop("k1")
        self.assertIsNone(self.store.cache_get("k1"))

    def test_stats_and_daily(self):
        self.store.bump("downloads")
        self.store.bump("bytes_sent", 5 * MB)
        self.store.user_bump(42)
        self.store.user_bump(42)
        stats = self.store.stats()
        self.assertEqual(stats["downloads"], 1)
        self.assertEqual(stats["bytes_sent"], 5 * MB)
        self.assertEqual(self.store.user_today(42), 2)
        self.assertEqual(self.store.user_today(43), 0)


class TestFairQueue(unittest.TestCase):
    def test_parallel_workers(self):
        queue = dl.FairQueue(workers=3, per_user_max=10)
        barrier = threading.Barrier(3, timeout=5)
        done = []

        def job(job_obj):
            barrier.wait()          # only passes if 3 run at once
            done.append(job_obj.id)

        for user in (1, 2, 3):
            job_obj, _ = queue.enqueue(user, job)
            self.assertIsNotNone(job_obj)
        deadline = time.time() + 5
        while len(done) < 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(done), 3)

    def test_fairness_other_user_jumps_ahead(self):
        queue = dl.FairQueue(workers=1, per_user_max=10)
        release = threading.Event()
        order = []

        def blocker(job_obj):
            release.wait(5)
            order.append("blocker")

        queue.enqueue(1, blocker)
        time.sleep(0.1)             # blocker running
        queue.enqueue(1, lambda j: order.append("user1-second"))
        queue.enqueue(2, lambda j: order.append("user2-first"))
        release.set()
        deadline = time.time() + 5
        while len(order) < 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(order,
                         ["blocker", "user2-first", "user1-second"])

    def test_per_user_cap_and_cancel_pending(self):
        queue = dl.FairQueue(workers=1, per_user_max=2)
        release = threading.Event()
        queue.enqueue(1, lambda j: release.wait(5))
        time.sleep(0.1)
        job2, _ = queue.enqueue(1, lambda j: None)
        self.assertIsNotNone(job2)
        job3, reason = queue.enqueue(1, lambda j: None)
        self.assertIsNone(job3)
        self.assertEqual(reason, "per_user")
        # another user cannot cancel my job; I can
        self.assertFalse(queue.cancel(job2.id, user_id=99))
        self.assertTrue(queue.cancel(job2.id, user_id=1))
        release.set()

    def test_crashing_job_never_kills_worker(self):
        queue = dl.FairQueue(workers=1, per_user_max=10)
        done = threading.Event()
        queue.enqueue(1, lambda j: (_ for _ in ()).throw(
            RuntimeError("boom")))
        queue.enqueue(1, lambda j: done.set())
        self.assertTrue(done.wait(5))


class TestTelegramHelpers(unittest.TestCase):
    def test_retry_after(self):
        data = {"ok": False, "error_code": 429,
                "parameters": {"retry_after": 17}}
        self.assertEqual(dl.retry_after_seconds(data), 17)
        self.assertIsNone(dl.retry_after_seconds(
            {"ok": False, "error_code": 400}))
        self.assertIsNone(dl.retry_after_seconds({"ok": True}))

    def test_extract_ids(self):
        result = {"result": {"video": {"file_id": "v1"}}}
        self.assertEqual(dl.extract_file_id(result, "video"), "v1")
        group = {"result": [{"video": {"file_id": "a"}},
                            {"video": {"file_id": "b"}}]}
        self.assertEqual(
            dl.extract_group_file_ids(group, "video"), ["a", "b"])
        photos = {"result": [{"photo": [{"file_id": "s"},
                                        {"file_id": "big"}]}]}
        self.assertEqual(
            dl.extract_group_file_ids(photos, "photo"), ["big"])

    def test_caption_metadata(self):
        caption = dl.build_caption(
            {"title": "مقطع", "uploader": "قناة", "duration": 95,
             "size": 12 * MB}, "يوتيوب")
        self.assertIn("مقطع", caption)
        self.assertIn("قناة", caption)
        self.assertIn("1:35", caption)
        self.assertIn("12.0MB", caption)
        no_dims = dl.build_caption(
            {"title": "مقطع", "send_kind": "video",
             "width": None, "height": None, "size": 3 * MB},
            "إنستغرام")
        self.assertIn("الدقة غير معلنة", no_dims)
        self.assertNotIn("None", no_dims)
        self.assertEqual(dl.dims_text({"width": 1080,
                                       "height": 1920}),
                         "1080×1920")

    def test_flood_retry_in_multipart(self):
        import json as json_mod
        calls = {"n": 0}

        class FakeResp:
            status = 200

            def read(self):
                if calls["n"] == 1:
                    return json_mod.dumps({
                        "ok": False, "error_code": 429,
                        "parameters": {"retry_after": 0},
                        "description": "Too Many Requests"}).encode()
                return json_mod.dumps(
                    {"ok": True, "result": {"video": {
                        "file_id": "v9"}}}).encode()

        class FakeConn:
            def __init__(self, *a, **k):
                calls["n"] += 1

            def putrequest(self, *a):
                pass

            def putheader(self, *a):
                pass

            def endheaders(self):
                pass

            def send(self, data):
                pass

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        original = dl.http.client.HTTPSConnection
        dl.http.client.HTTPSConnection = FakeConn
        try:
            with tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "v.mp4")
                with open(path, "wb") as fh:
                    fh.write(b"x" * 100)
                result = dl.send_file("TOKEN", 1, path, "video")
            self.assertEqual(
                dl.extract_file_id(result, "video"), "v9")
            self.assertEqual(calls["n"], 2)   # retried after 429
        finally:
            dl.http.client.HTTPSConnection = original


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class TestFfmpegReal(unittest.TestCase):
    def _make_video(self, td, seconds=3):
        path = os.path.join(td, "in.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", f"testsrc=duration={seconds}:size=640x360:rate=15",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
             "-c:v", "libx264", "-c:a", "aac", "-shortest", path],
            check=True, capture_output=True)
        return path

    def test_gif_frames_voice_compress(self):
        with tempfile.TemporaryDirectory() as td:
            video = self._make_video(td)
            gif = dl.make_gif(video, td)
            self.assertTrue(gif.endswith(".gif"))
            self.assertGreater(os.path.getsize(gif), 0)
            frames = dl.extract_frames(video, td, count=5)
            self.assertEqual(len(frames), 5)
            voice = dl.convert_voice(video, td)
            self.assertTrue(voice.endswith(".ogg"))
            self.assertGreater(os.path.getsize(voice), 0)
            small = dl.compress_file(video, 1, 3, td)
            self.assertLessEqual(os.path.getsize(small),
                                 1 * MB * 1.02 + 1024)


class TestNoCredentialPaths(unittest.TestCase):
    def test_source_has_no_cookie_option(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        for name in ("bot.py", "downloader.py"):
            with open(os.path.join(root, name),
                      encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("cookies.txt", src)
            self.assertNotIn("COOKIES", src)
            # token only from environment
            self.assertNotIn("api.telegram.org/bot\"", src)


class _FakeYDL:
    """Fake yt-dlp: writes files per opts, no network."""

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=True):
        for hook in self.opts.get("progress_hooks") or []:
            hook({"status": "downloading", "downloaded_bytes": 50,
                  "total_bytes": 100})
        outtmpl = self.opts["outtmpl"]
        workdir = os.path.dirname(outtmpl)
        if self.opts.get("writesubtitles"):
            for lang in ("ar", "en"):
                with open(os.path.join(
                        workdir, f"subs.{lang}.srt"), "w") as fh:
                    fh.write("1\n00:00:01,000 --> 00:00:02,000\nنص\n")
        elif "item-" in outtmpl:
            for i in range(1, 4):
                with open(os.path.join(
                        workdir, f"item-{i:02d}.mp4"), "wb") as fh:
                    fh.write(b"x" * 2048)
        elif self.opts.get("writethumbnail"):
            with open(os.path.join(workdir, "media.jpg"), "wb") as fh:
                fh.write(b"x" * 1024)
        else:
            ext = "mp3" if self.opts.get("postprocessors") else "mp4"
            with open(os.path.join(
                    workdir, f"media.{ext}"), "wb") as fh:
                fh.write(b"x" * 4096)
        return {"id": "x", "title": "عنوان", "uploader": "قناة",
                "duration": 60, "webpage_url": url, "formats": []}


class TestDownloadWithFakeYDL(unittest.TestCase):
    def setUp(self):
        import types
        self._saved = sys.modules.get("yt_dlp")
        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = _FakeYDL
        utils = types.ModuleType("yt_dlp.utils")
        utils.download_range_func = lambda chapters, ranges: ranges
        fake.utils = utils
        sys.modules["yt_dlp"] = fake
        sys.modules["yt_dlp.utils"] = utils

    def tearDown(self):
        if self._saved is not None:
            sys.modules["yt_dlp"] = self._saved
        else:
            sys.modules.pop("yt_dlp", None)
        sys.modules.pop("yt_dlp.utils", None)

    def test_single_video_and_mp3(self):
        with tempfile.TemporaryDirectory() as td:
            path, meta = dl.download_media(
                "https://youtu.be/abc", "youtube",
                {"kind": "video", "height": 720, "duration": 60}, td)
            self.assertEqual(meta["send_kind"], "video")
            self.assertTrue(os.path.isfile(path))
        with tempfile.TemporaryDirectory() as td:
            path, meta = dl.download_media(
                "https://youtu.be/abc", "youtube",
                {"kind": "mp3", "bitrate": 192, "duration": 60}, td)
            self.assertEqual(meta["send_kind"], "mp3")

    def test_album_all_items(self):
        with tempfile.TemporaryDirectory() as td:
            paths, meta = dl.download_album(
                "https://www.instagram.com/p/abc/", "instagram", td)
            self.assertEqual(len(paths), 3)
            self.assertEqual(meta["send_kind"], "video_album")
            self.assertEqual(meta["count"], 3)

    def test_subtitles_documents(self):
        with tempfile.TemporaryDirectory() as td:
            paths, meta = dl.download_media(
                "https://youtu.be/abc", "youtube",
                {"kind": "subs", "duration": 60}, td)
            self.assertEqual(len(paths), 2)
            self.assertEqual(meta["send_kind"], "documents")

    def test_cancel_during_download(self):
        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(dl.JobCancelled):
                dl.download_media(
                    "https://youtu.be/abc", "youtube",
                    {"kind": "video", "duration": 60}, td,
                    cancel_event=cancel)


if __name__ == "__main__":
    unittest.main()
