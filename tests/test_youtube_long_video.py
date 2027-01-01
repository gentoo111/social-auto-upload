# Language: 中文
"""普通视频（横屏或超过三分钟）的完整上传流程：无窗口 Chrome + 本地假 Studio 页面，不连 YouTube。"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patchright.async_api import Page

import studio_publish as sp
from uploader.youtube_uploader import main as yt

VIDEO_ID = "abcDEF_1234"
CHANNEL = "https://studio.youtube.com/channel/UCfixture01"
HAS_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").exists()

UPLOAD_PAGE = """<!doctype html><meta charset="utf-8">
<style>[hidden]{display:none} tp-yt-paper-radio-button,ytcp-video-share-dialog,
ytcp-uploads-still-processing-dialog,ytcp-prechecks-warning-dialog{display:block}
ytcp-video-share-dialog[hidden],ytcp-uploads-still-processing-dialog[hidden],
ytcp-prechecks-warning-dialog[hidden]{display:none}</style>
<input type="file">
<ytcp-uploads-dialog id="dialog" hidden>
  <div id="title-textarea"><div id="textbox" contenteditable="true">clip</div></div>
  <div id="description-textarea"><div id="textbox" contenteditable="true"></div></div>
  <tp-yt-paper-radio-button name="VIDEO_MADE_FOR_KIDS_NOT_MFK">not for kids</tp-yt-paper-radio-button>
  <button id="toggle-button">Show more</button>
  <div id="more" hidden>
    <tp-yt-paper-radio-button name="VIDEO_HAS_ALTERED_CONTENT_YES">Yes</tp-yt-paper-radio-button></div>
  <div id="visibility" hidden>
    <tp-yt-paper-radio-button name="PRIVATE">Private</tp-yt-paper-radio-button>
    <tp-yt-paper-radio-button name="PUBLIC">Public</tp-yt-paper-radio-button></div>
  <span class="progress-label">Uploading 12% ...</span>
  <a href="__LINK__">link</a>
  <button id="next-button">Next</button><button id="done-button" hidden>Publish</button>
</ytcp-uploads-dialog>
<ytcp-prechecks-warning-dialog hidden><button id="publish-button">Publish</button></ytcp-prechecks-warning-dialog>
<button id="close-button">Close</button>
<ytcp-video-share-dialog hidden>Video published</ytcp-video-share-dialog>
<ytcp-uploads-still-processing-dialog hidden>Video processing</ytcp-uploads-still-processing-dialog>
<script>
const cfg = __CFG__, $ = (s) => document.querySelector(s), picked = []; let step = 0;
$('input').onchange = () => { $('#dialog').hidden = false;
  if (cfg.uploads) setTimeout(() => $('.progress-label').textContent = 'Checks complete', 600); };
$('#toggle-button').onclick = () => $('#more').hidden = false;
document.querySelectorAll('tp-yt-paper-radio-button').forEach((r) => r.onclick = () => {
  picked.push(r.getAttribute('name')); r.setAttribute('checked', ''); });
$('#next-button').onclick = () => { if (++step === 3) {
  $('#visibility').hidden = false; $('#done-button').hidden = false; } };
const shown = () => { if (cfg.dialog) $(cfg.dialog).hidden = false; };
$('#done-button').onclick = () => {
  fetch('/fx/publish', { method: 'POST', body: JSON.stringify({ picked,
    title: $('#title-textarea #textbox').innerText, progress: $('.progress-label').textContent }) });
  if (cfg.prechecks) $('ytcp-prechecks-warning-dialog').hidden = false; else shown(); };
$('#publish-button').onclick = () => { $('ytcp-prechecks-warning-dialog').hidden = true; shown(); };
</script>"""


class FakeStudio:
    """answers：内容列表每次被查看时，这条视频显示的可见性（最后一个一直重复）。"""

    def __init__(self, tab="upload", answers=("Public",), uploads=True, prechecks=False,
                 dialog="ytcp-video-share-dialog", link=f"https://youtu.be/{VIDEO_ID}"):
        self.tab, self.answers, self.link = tab, list(answers), link
        self.cfg = {"uploads": uploads, "prechecks": prechecks, "dialog": dialog}
        self.published, self.lists, self.unknown = [], [], []

    async def route(self, route):
        url = route.request.url
        if url == yt.UPLOAD_URL:
            body = f"<script>location.replace('{CHANNEL}/videos/upload?d=ud')</script>"
        elif url.endswith("/videos/upload?d=ud"):
            body = UPLOAD_PAGE.replace("__CFG__", json.dumps(self.cfg)).replace("__LINK__", self.link)
        elif url.endswith("/fx/publish"):
            self.published.append(json.loads(route.request.post_data))
            body = ""
        elif url.startswith(CHANNEL + "/videos/"):
            tab = url.rsplit("/", 1)[1]
            self.lists.append(tab)
            body = "<p>no videos</p>"
            if tab == self.tab and self.published:
                answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
                body = (f"<ytcp-video-row><a href='/video/{VIDEO_ID}/edit'>v</a>"
                        f"<div class='tablecell-visibility'>{answer}</div></ytcp-video-row>")
        else:
            self.unknown.append(url)
            return await route.abort()
        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)


@unittest.skipUnless(HAS_CHROME, "needs Google Chrome")
class YouTubeLongVideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.video = Path(self.tmp.name) / "clip.mp4"
        self.video.write_bytes(b"x")
        (Path(self.tmp.name) / "youtube_a.json").write_text("{}")

    def publish(self, studio, **extra):
        real_wait = Page.wait_for_timeout

        async def routed(context):
            await context.route("**/*", studio.route)
            return context

        async def quick(page, ms):
            await real_wait(page, ms / 10)

        init = yt.YouTubeVideo.__init__

        def headless(app, *args, **kw):
            init(app, *args, **{**kw, "headless": True})

        job = {"platform": "youtube", "account": "a", "video": str(self.video), "title": "How tides work",
               "description": "D", "visibility": "public", "ai": True, "timeout_s": 100, **extra}
        # 只在校验时需要 SAU_PROFILE_ROOT；浏览器走普通无窗口 Chrome，不开账号资料夹。
        with mock.patch.dict(os.environ, {"SAU_PROFILE_ROOT": self.tmp.name}), \
                mock.patch("utils.profile_browser.enabled", lambda: False), \
                mock.patch.object(yt, "set_init_script", routed), \
                mock.patch.object(yt.YouTubeVideo, "__init__", headless), \
                mock.patch.object(Page, "wait_for_timeout", quick):
            result = asyncio.run(sp.run(job))
        self.assertEqual(studio.unknown, [], "only the fake pages are opened")
        return result

    def long(self, studio, **extra):
        return self.publish(studio, **{"youtube_kind": "video", "upload_timeout_s": 60,
                                       "process_timeout_s": 20, **extra})

    def test_regular_video_is_public_declared_and_returns_the_watch_link(self):
        studio = FakeStudio(answers=("Processing", "Public"), dialog="ytcp-uploads-still-processing-dialog",
                            prechecks=True)
        result = self.long(studio)
        self.assertEqual((result["ok"], result["code"]), (True, "PUBLISHED"), result)
        self.assertEqual(result["url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
        self.assertEqual(len(studio.published), 1)
        self.assertEqual(studio.published[0]["title"], "How tides work")
        self.assertEqual(studio.published[0]["progress"], "Checks complete")
        self.assertEqual(studio.published[0]["picked"],
                         ["VIDEO_MADE_FOR_KIDS_NOT_MFK", "VIDEO_HAS_ALTERED_CONTENT_YES", "PUBLIC"])

    def test_a_video_youtube_files_under_shorts_is_still_found(self):
        result = self.long(FakeStudio(tab="short"))
        self.assertEqual(result["code"], "PUBLISHED", result)

    def test_a_dialog_without_a_public_row_is_unconfirmed_and_keeps_the_link(self):
        studio = FakeStudio(answers=("Draft",))
        result = self.long(studio, process_timeout_s=3)
        self.assertEqual((result["ok"], result["code"]), (False, "PUBLISH_UNCONFIRMED"), result)
        self.assertEqual(result["url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
        self.assertIn("Draft", result["message"])
        self.assertEqual(len(studio.published), 1, "never submitted twice")

    def test_an_unfinished_upload_is_never_published(self):
        studio = FakeStudio(uploads=False)
        result = self.long(studio, upload_timeout_s=10)
        self.assertEqual(result["code"], "FAILED", result)
        self.assertIn("未发布", result["message"])
        self.assertEqual(studio.published, [])

    def test_shorts_keep_their_link_and_dialog_confirmation(self):
        studio = FakeStudio(link=f"https://youtube.com/shorts/{VIDEO_ID}")
        result = self.publish(studio)
        self.assertEqual(result, {"ok": True, "code": "PUBLISHED", "message": "published",
                                  "url": f"https://youtube.com/shorts/{VIDEO_ID}"})
        self.assertEqual(studio.lists, [], "the share dialog alone confirms a Short, as before")

    def test_shorts_fall_back_to_the_shorts_list(self):
        studio = FakeStudio(tab="short", dialog=None, link=f"https://youtube.com/shorts/{VIDEO_ID}")
        result = self.publish(studio)
        self.assertEqual(result["code"], "PUBLISHED", result)
        self.assertEqual(studio.lists, ["short"])


if __name__ == "__main__":
    unittest.main()
