import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import studio_publish as sp


class StudioPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "clip.mp4"
        self.video.write_bytes(b"x")
        self.env = mock.patch.dict(os.environ, {"SAU_PROFILE_ROOT": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def job(self, **extra):
        return {"platform": "youtube", "account": "油管", "video": str(self.video), "title": "T",
                "description": "D", "tags": ["#dog", "bulldog"], "visibility": "private", "ai": True, **extra}

    def test_bad_requests_never_reach_a_browser(self):
        for job in ({}, self.job(platform="weibo"), self.job(video="/nope.mp4"), self.job(visibility="friends")):
            result = asyncio.run(sp.run(job))
            self.assertEqual(result["code"], "BAD_REQUEST")

    def test_youtube_job_maps_privacy_and_ai_onto_the_uploader(self):
        seen = {}

        class FakeYouTube:
            def __init__(self, title, video, tags, account_file, **kw):
                seen.update(title=title, video=video, tags=tags, account_file=account_file, **kw)
                self.video_url = "https://youtu.be/abc"

            async def main(self):
                pass

        module = types.SimpleNamespace(YouTubeVideo=FakeYouTube)
        with mock.patch.dict(sys.modules, {"uploader.youtube_uploader.main": module}):
            result = asyncio.run(sp.run(self.job()))
        self.assertEqual(result, {"ok": True, "code": "PUBLISHED", "message": "published", "url": "https://youtu.be/abc"})
        self.assertEqual(seen["visibility"], "private")
        self.assertTrue(seen["altered_content"])
        self.assertEqual(seen["tags"], ["dog", "bulldog"])
        self.assertEqual(Path(seen["account_file"]).name, "youtube_油管.json")

    def test_douyin_location_is_passed_and_reported(self):
        seen = {}

        class FakeDouyin:
            def __init__(self, title, video, tags, date, account_file, **kw):
                seen.update(kw)
                self.location_set = "New Zealand" if kw.get("location") else None
                self.location_error = None

            async def douyin_upload_video(self):
                pass

        module = types.SimpleNamespace(DouYinVideo=FakeDouyin)
        with mock.patch.dict(sys.modules, {"uploader.douyin_uploader.main": module}):
            result = asyncio.run(sp.run(self.job(platform="douyin", visibility="public", location="New Zealand")))
            plain = asyncio.run(sp.run(self.job(platform="douyin", visibility="public")))
        self.assertEqual(seen["location"], None)  # the last call had no location
        self.assertEqual(result["location"], "New Zealand")
        self.assertNotIn("location_error", result)
        self.assertNotIn("location", plain)

    def test_channels_job_runs_the_tencent_uploader(self):
        seen = {}

        class FakeTencent:
            def __init__(self, title, video, tags, date, account_file, **kw):
                seen.update(title=title, video=video, tags=tags, date=date, account_file=account_file, **kw)

            async def main(self):
                pass

        module = types.SimpleNamespace(TencentVideo=FakeTencent)
        with mock.patch.dict(sys.modules, {"uploader.tencent_uploader.main": module}):
            result = asyncio.run(sp.run(self.job(platform="channels", account="a1", visibility="public")))
        self.assertEqual(result, {"ok": True, "code": "PUBLISHED", "message": "published", "url": None})
        self.assertEqual((seen["title"], seen["desc"], seen["date"]), ("T", "D", 0))
        self.assertEqual(Path(seen["account_file"]).name, "channels_a1.json")

    def test_channels_unconfirmed_and_login_errors_are_classified(self):
        self.assertEqual(sp.classify(RuntimeError("发布未在预期时间内完成，未确认是否已发表，不要重发；请检查视频号后台")),
                         "PUBLISH_UNCONFIRMED")
        self.assertEqual(sp.classify(RuntimeError("视频号 cookie 已失效（被跳转到登录页），请重新扫码登录后再发布")),
                         "LOGIN_REQUIRED")

    def test_login_reports_whether_the_platform_is_really_signed_in(self):
        job = {"action": "login", "platform": "channels", "account": "a1"}

        async def window_closed(_job):
            return {"signed_in": False, "message": "视频号仍跳转到登录页，扫码没有生效"}

        with mock.patch.object(sp, "login", window_closed):
            result = asyncio.run(sp.run(job))
        self.assertEqual((result["ok"], result["code"]), (False, "LOGIN_REQUIRED"))

        async def signed_in(_job):
            return {"signed_in": True, "message": "视频号后台已登录"}

        with mock.patch.object(sp, "login", signed_in):
            result = asyncio.run(sp.run(job))
        self.assertEqual((result["ok"], result["code"]), (True, "LOGGED_IN"))

        async def unchecked(_job):
            return {"signed_in": None, "message": "login window closed (no login check for this platform)"}

        with mock.patch.object(sp, "login", unchecked):
            result = asyncio.run(sp.run(dict(job, platform="youtube")))
        self.assertEqual(result["code"], "LOGGED_IN")
        self.assertIn("channels", sp.LOGIN_CHECKS)

    def test_every_published_platform_has_a_login_check(self):
        self.assertEqual(set(sp.LOGIN_CHECKS), {"channels", "douyin", "tiktok", "youtube", "instagram", "facebook", "x"})

    def test_login_checks_read_the_login_redirect(self):
        class Page:
            def __init__(self, url, texts=()):
                self.url, self.texts = url, texts

            def get_by_text(self, text):
                page = self

                class L:
                    async def count(self):
                        return int(text in page.texts)
                return L()

        run = asyncio.run
        self.assertFalse(run(sp._douyin_out(Page("https://creator.douyin.com/creator-micro/content/upload"))))
        self.assertTrue(run(sp._douyin_out(Page("https://creator.douyin.com/creator-micro/content/upload", ("扫码登录",)))))
        self.assertTrue(run(sp._douyin_out(Page("https://creator.douyin.com/"))))
        self.assertTrue(run(sp._tiktok_out(Page("https://www.tiktok.com/login?redirect_url=x"))))
        self.assertFalse(run(sp._tiktok_out(Page("https://www.tiktok.com/tiktokstudio/upload?lang=en"))))
        self.assertTrue(run(sp._youtube_out(Page("https://accounts.google.com/v3/signin/identifier"))))
        self.assertFalse(run(sp._youtube_out(Page("https://studio.youtube.com/channel/UC1"))))
        self.assertTrue(run(sp._x_out(Page("https://x.com/i/flow/login"))))
        self.assertFalse(run(sp._x_out(Page("https://x.com/home"))))

    def test_a_failed_login_check_is_not_taken_as_signed_out(self):
        async def closed(*_a, **_k):
            return None

        async def broken(_job):
            raise TimeoutError("page did not load")

        class Ctx:
            pages = [object()]

            def on(self, *_a):
                pass

        with mock.patch.dict(sp.LOGIN_CHECKS, {"douyin": broken}), \
                mock.patch("utils.profile_browser.async_playwright") as pw:
            ctx = Ctx()
            ctx.pages = []
            browser = mock.AsyncMock()
            browser.new_context.return_value = ctx
            manager = mock.AsyncMock()
            manager.__aenter__.return_value.chromium.launch = mock.AsyncMock(return_value=browser)
            pw.return_value = manager
            page = mock.AsyncMock()
            ctx.new_page = mock.AsyncMock(return_value=page)
            state = asyncio.run(sp.login({"platform": "douyin", "account": "a1"}))
        self.assertIsNone(state["signed_in"])

    def test_remote_qr_login_is_channels_only_and_needs_a_qr_file(self):
        self.assertIsNotNone(sp.validate({"action": "login_qr", "platform": "channels", "account": "a"}))
        self.assertIsNotNone(sp.validate({"action": "login_qr", "platform": "douyin", "account": "a", "qr_file": "/q"}))
        self.assertIsNone(sp.validate({"action": "login_qr", "platform": "channels", "account": "a", "qr_file": "/q"}))

        async def done(_job):
            return {"signed_in": True, "message": "视频号后台已登录"}

        with mock.patch.object(sp, "login_qr", done):
            result = asyncio.run(sp.run({"action": "login_qr", "platform": "channels", "account": "a", "qr_file": "/q"}))
        self.assertEqual(result["code"], "LOGGED_IN")

    def test_qr_state_file_is_replaced_whole(self):
        path = str(Path(self.tmp.name) / "qr.json")
        sp._write_state(path, {"state": "qr", "qr": "data:image/png;base64,AA", "scanned": False})
        state = json.loads(Path(path).read_text())
        self.assertEqual((state["state"], state["scanned"]), ("qr", False))
        self.assertIn("at", state)

    def test_x_posts_text_with_optional_images(self):
        seen = {}

        class FakeX:
            def __init__(self, text, account_file, media=None, reply=""):
                seen.update(text=text, account_file=account_file, media=media, reply=reply)
                self.url = "https://x.com/i/status/1"
                self.reply_url = "https://x.com/i/status/2" if reply else None
                self.reply_error = None

            async def main(self):
                pass

        image = Path(self.tmp.name) / "shot.png"
        image.write_bytes(b"x")
        module = types.SimpleNamespace(XPost=FakeX)
        job = {"platform": "x", "account": "apps", "title": "New app", "description": "https://a.b/c",
               "images": [str(image)]}
        with mock.patch.dict(sys.modules, {"uploader.x_uploader.main": module}):
            result = asyncio.run(sp.run(job))
            self.assertEqual(result["url"], "https://x.com/i/status/1")
            self.assertEqual(seen["text"], "New app\nhttps://a.b/c")
            self.assertEqual(seen["media"], [str(image)])
            self.assertEqual(Path(seen["account_file"]).name, "x_apps.json")
            text_only = asyncio.run(sp.run({**job, "images": []}))
            self.assertEqual(seen["media"], [])
            replied = asyncio.run(sp.run({**job, "reply": "https://apps.apple.com/app/id1?ct=x"}))
        self.assertEqual(replied["reply_url"], "https://x.com/i/status/2")
        self.assertEqual(seen["reply"], "https://apps.apple.com/app/id1?ct=x")
        self.assertNotIn("reply_url", text_only)
        self.assertEqual(text_only["code"], "PUBLISHED")
        self.assertEqual(asyncio.run(sp.run({"platform": "x", "account": "apps"}))["code"], "BAD_REQUEST")

    def test_failures_are_classified(self):
        class VerificationRequired(RuntimeError):
            pass

        self.assertEqual(sp.classify(VerificationRequired("x")), "VERIFY_REQUIRED")
        self.assertEqual(sp.classify(TimeoutError("已点击 Post，但未确认")), "PUBLISH_UNCONFIRMED")
        self.assertEqual(sp.classify(RuntimeError("YouTube 登录态失效，请重新执行 login")), "LOGIN_REQUIRED")
        self.assertEqual(sp.classify(RuntimeError("未找到抖音「仅自己可见」，拒绝继续发布")), "FAILED")

    def test_main_prints_one_json_line(self):
        with mock.patch.object(sys, "stdin", types.SimpleNamespace(read=lambda: "not json")), \
                mock.patch("builtins.print") as out:
            self.assertEqual(sp.main(), 1)
        self.assertEqual(json.loads(out.call_args.args[0])["code"], "BAD_REQUEST")


if __name__ == "__main__":
    unittest.main()
