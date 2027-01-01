# -*- coding: utf-8 -*-
"""YouTube uploader (browser automation via YouTube Studio).

Unlike the other platforms here, YouTube also offers an official Data API. We deliberately
use browser automation instead, because videos uploaded through an *unaudited* API project
are force-locked to private and cannot be made public without passing Google's compliance
audit (which is impractical for personal/single-channel use). Browser automation has no such
restriction and can publish public videos right away, and it matches the cookie-based pattern
used by every other uploader in this project.

Login is interactive (Google account, no QR code): the browser opens, the user signs in, and
the storage_state is saved. Reuse it afterwards for fully unattended uploads.
"""
import asyncio
import math
import re
import time
from pathlib import Path

from patchright.async_api import Page, Playwright
from utils.profile_browser import async_playwright  # fork: per-account Chrome profiles

from conf import DEBUG_MODE
from uploader.base_video import BaseVideoUploader
from utils.base_social_media import set_init_script
from utils.log import youtube_logger

try:
    # 国内直连 youtube.com 会超时，且 patchright 启的 chromium 不吃系统代理。
    # 在 conf.py 设 YT_PROXY = "http://127.0.0.1:7890"（本地代理端口）即可；不设则不走代理。
    from conf import YT_PROXY
except Exception:
    YT_PROXY = None

STUDIO_URL = "https://studio.youtube.com"
UPLOAD_URL = "https://www.youtube.com/upload"
VISIBILITY = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


def _build_login_result(success, status, message, account_file, current_url=""):
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "current_url": current_url,
    }


async def cookie_auth(account_file) -> bool:
    """登录态是否仍有效：带 cookie 打开 Studio，没被踢到 Google 登录页且进入了频道页即有效。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel="chrome")
        try:
            context = await browser.new_context(storage_state=account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            await page.goto(STUDIO_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            url = page.url
            if "accounts.google.com" in url or "/signin" in url.lower():
                return False
            return "/channel/" in url
        except Exception:
            return False
        finally:
            await browser.close()


async def youtube_cookie_gen(account_file, headless: bool = False):
    """交互式登录：开浏览器让用户登录 Google/YouTube，进入频道页后保存 storage_state。"""
    async with async_playwright() as playwright:
        # 登录必须显形，让用户输账号密码/二步验证
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(STUDIO_URL, wait_until="domcontentloaded")
        youtube_logger.info(_msg("🔐", "请在弹出的浏览器里登录 Google / YouTube 账号，登录后会自动保存"))
        ok = False
        for _ in range(600):  # 最多等 10 分钟
            if "/channel/" in page.url:
                await page.wait_for_timeout(2000)  # 让 cookie 落定
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await context.storage_state(path=account_file)
            youtube_logger.success(_msg("✅", f"YouTube 登录态已保存: {account_file}"))
        else:
            youtube_logger.error(_msg("😵", "等待登录超时，未保存登录态"))
        await browser.close()
        return _build_login_result(ok, "logged_in" if ok else "timeout",
                                   "登录成功" if ok else "登录超时", account_file, page.url)


async def youtube_setup(account_file, handle: bool = False, return_detail: bool = False, headless: bool = False):
    """校验登录态，失效且 handle=True 时拉起交互式登录。"""
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        youtube_logger.info(_msg("🥹", "YouTube 登录态不存在或失效，准备打开浏览器登录"))
        result = await youtube_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _build_login_result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


async def _dismiss_autocomplete(page: Page):
    """关掉 # 话题 / @ 提及 自动补全下拉浮层（会挡住后续“继续/发布”按钮）。

    先 blur 失焦；若浮层仍可见再补一次 Escape——仅在检测到浮层时才按，
    避免在没有浮层时误关掉整个上传对话框。"""
    try:
        await page.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")
    except Exception:
        pass
    try:
        dropdown = page.locator("tp-yt-iron-dropdown:visible")
        if await dropdown.count() > 0:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
    except Exception:
        pass


async def _fill_editable(page: Page, selector: str, text: str):
    """填 YouTube Studio 的 contenteditable 富文本框（标题/简介），先清空再输入。

    用 fill() 一次性灌入而非逐字 type()：标题/简介里的 # 字符（如 #Shorts）会触发
    YouTube 的话题自动补全下拉浮层；逐字输入会让浮层持续跟随光标弹出、盖住输入框与
    后续“继续/发布”按钮，导致上传流程卡死。fill() 一次性写入不会逐字触发补全。"""
    box = page.locator(selector).first
    await box.wait_for(state="visible", timeout=30000)
    await box.click()
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Delete")
    try:
        await box.fill(text)            # 一次性灌入，不逐字触发 # 话题自动补全
    except Exception:
        await box.type(text, delay=6)   # 个别 contenteditable 不支持 fill 时退回逐字输入
    await page.wait_for_timeout(400)
    await _dismiss_autocomplete(page)   # 收尾关掉可能弹出的补全浮层


async def _click_if_present(page: Page, selector: str, timeout: int = 4000) -> bool:
    try:
        el = page.locator(selector).first
        await el.wait_for(state="visible", timeout=timeout)
        await el.click()
        return True
    except Exception:
        return False


# After Publish, YouTube shows one of these once the video has really gone out.
PUBLISHED_DIALOGS = "ytcp-video-share-dialog, ytcp-uploads-still-processing-dialog"
# While its checks are still running, Publish first opens this warning; it needs a second Publish,
# otherwise the video stays a draft (10-29..11-01: most "published" Shorts were left as drafts).
PRECHECKS_PUBLISH = (
    "ytcp-prechecks-warning-dialog #publish-button, "
    "ytcp-prechecks-warning-dialog #primary-action-button, "
    "ytcp-prechecks-warning-dialog ytcp-button:has-text('Publish')"
)


async def _video_id(page: Page, scope: str = "ytcp-uploads-dialog") -> str:
    """The new video's id from the upload dialog's "Video link" (youtube.com/shorts/<id>)."""
    try:
        for href in await page.locator(f"{scope} a[href*='youtu']").evaluate_all(
                "els => els.map(e => e.href)"):
            m = re.search(r"(?:shorts/|youtu\.be/|[?&]v=)([\w-]{11})", href or "")
            if m:
                return m.group(1)
    except Exception:
        pass
    return ""


async def _studio_visibility(page: Page, video_id: str, tab: str = "short", rounds: int = 4) -> str:
    """Read the video's visibility from the Studio content list, the page the owner checks.

    11-02..11-08: twelve Shorts went Public while no share dialog was seen, so the dialog alone
    is not a reliable signal. Returns e.g. "Public", "Draft", or "" when the row is not found."""
    if not video_id:
        return ""
    check = await page.context.new_page()
    try:
        m = re.search(r"/channel/([\w-]+)", page.url)
        if not m:
            await check.goto("https://studio.youtube.com/", wait_until="domcontentloaded")
            await check.wait_for_timeout(5000)
            m = re.search(r"/channel/([\w-]+)", check.url)
        if not m:
            return ""
        for _ in range(rounds):
            await check.goto(f"https://studio.youtube.com/channel/{m.group(1)}/videos/{tab}",
                             wait_until="domcontentloaded")
            await check.wait_for_timeout(6000)
            vis = await check.evaluate(
                """id => { for (const r of document.querySelectorAll('ytcp-video-row')) {
                     // published rows link /video/<id>/edit; draft rows only carry it in the thumbnail
                     if (r.innerHTML.includes(id))
                       return ((r.querySelector('.tablecell-visibility') || {}).innerText || '').trim(); }
                   return ''; }""", video_id)
            if vis:
                return vis.split("\n")[0].strip()
    except Exception:
        pass
    finally:
        await check.close()
    return ""


async def _wait_visibility(page: Page, video_id: str, wanted: str, timeout_s: float) -> str:
    """Regular videos: look at Studio's list until the video shows `wanted`; returns the last value seen.

    YouTube decides itself what is a Short (a square clip can be one), so both tabs are read."""
    deadline, seen = time.monotonic() + timeout_s, ""
    while True:
        for tab in ("upload", "short"):
            found = await _studio_visibility(page, video_id, tab, rounds=1)
            if found:
                seen = found
                break
        if seen.lower() == wanted.lower() or time.monotonic() >= deadline:
            return seen
        await page.wait_for_timeout(30000)


async def _confirm_published(page: Page, timeout_ms: int = 90000) -> bool:
    """Wait for YouTube's published confirmation, answering the precheck warning if it appears."""
    waited = 0
    while waited < timeout_ms:
        try:
            # A hidden copy of these dialogs can sit earlier in the DOM, so only count a visible one
            # (11-01: eight Shorts went Public while `.first` kept reporting not visible).
            if await page.locator(PUBLISHED_DIALOGS + " >> visible=true").count():
                return True
        except Exception:
            pass
        if await _click_if_present(page, PRECHECKS_PUBLISH, 500):
            youtube_logger.info(_msg("✅", "YouTube 仍在检查内容，已在提示框里再点发布"))
        await page.wait_for_timeout(1000)
        waited += 1500
    return False


async def _wait_upload_complete(page: Page, max_polls: int = 360) -> bool:
    """等网页上传从 X% 跑到 100% 再发布。浏览器上传靠窗口开着才传得完，
    若上传到一半就点发布并关闭浏览器，上传会被掐断卡在中途（如 76%）。
    出现“处理/检查/上传完成”或不再“正在上传”即视为传完。max_polls*5s=30min 上限。"""
    last = ""
    for _ in range(max_polls):
        txt = ""
        for sel in (".progress-label", "span.progress-label", "ytcp-video-upload-progress"):
            loc = page.locator(sel).first
            try:
                if await loc.count():
                    txt = (await loc.inner_text()).strip()
                    if txt:
                        break
            except Exception:
                pass
        if txt:
            if any(k in txt for k in ("处理", "检查", "上传完成", "已上传", "Processing", "complete", "Checks", "Finished")):
                youtube_logger.info(_msg("✅", f"上传完成: {txt[:40]}"))
                return True
            if txt != last:
                youtube_logger.info(_msg("⏳", f"上传中: {txt[:40]}"))
                last = txt
        await page.wait_for_timeout(5000)
    youtube_logger.warning(_msg("⚠️", f"等上传超时({max_polls * 5 // 60}min)"))
    return False


class PublishUnconfirmed(RuntimeError):
    """Publish was pressed but the video was not seen public; carries its link for the manual check."""

    def __init__(self, message: str, url: str = ""):
        super().__init__(f"{message}：未确认，不要重发，请到 YouTube Studio 核对")
        self.url = url


class VerificationRequired(RuntimeError):
    """Google asked to confirm the account (Verify it's you); stop and leave it to the owner."""


async def _assert_no_verification(page: Page) -> None:
    prompt = page.get_by_text(re.compile(r"Verify it.s you|验证您的身份|确认是您本人"))
    if await prompt.count() and await prompt.first.is_visible():
        raise VerificationRequired("YouTube 要求身份验证（Verify it's you），未发布；请主人在该账号的 Chrome 里完成验证")


async def _radio_checked(radio) -> bool:
    return await radio.evaluate(
        "e => e.hasAttribute('checked') || e.getAttribute('aria-checked') === 'true'")


NOT_FOR_KIDS = "ytcp-uploads-dialog tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']"


async def _answer_not_for_kids(page: Page) -> None:
    """Answer the required "made for kids" question and confirm it stuck.

    11-05..11-07: on a slow first upload the answer was lost, Next stayed disabled and seven
    Shorts were left as drafts behind a "visibility not selected" error."""
    radio = page.locator(NOT_FOR_KIDS).first
    for _ in range(3):
        try:
            await radio.wait_for(state="attached", timeout=20000)
            if await _radio_checked(radio):
                return
            await radio.scroll_into_view_if_needed(timeout=10000)
            await radio.click(timeout=10000)
        except Exception:
            pass
        for _ in range(6):
            if await radio.count() and await _radio_checked(radio):
                return
            await page.wait_for_timeout(500)
    raise RuntimeError("YouTube「不是面向儿童」没能选上，未发布")


class YouTubeVideo(BaseVideoUploader):
    def __init__(self, title, file_path, tags, account_file, *,
                 description="", thumbnail_path=None, playlist=None,
                 visibility="public", debug=DEBUG_MODE, headless=False,
                 altered_content=False, regular=False,
                 upload_timeout_s=1800, process_timeout_s=900):
        self.title = title
        self.file_path = str(file_path)
        self.tags = tags or []
        self.account_file = str(account_file)
        self.description = description or ""
        self.thumbnail_path = str(thumbnail_path) if thumbnail_path else None
        self.playlist = playlist
        self.visibility = visibility if visibility in VISIBILITY else "public"
        self.debug = debug
        self.headless = headless
        # Fork: answer "Altered content" with Yes (realistic AI-generated footage), and fail
        # instead of publishing when it cannot be confirmed.
        self.altered_content = altered_content
        # Fork: a regular video (not a Short) waits as long as its size and length need, goes out
        # only after the whole file is up, and counts as published once Studio's list says so.
        self.regular = regular
        self.upload_timeout_s = upload_timeout_s
        self.process_timeout_s = process_timeout_s
        self.video_url = ""

    async def _confirm_regular(self, page: Page, video_id: str) -> str:
        """After Publish on a regular video: its watch link once the list shows the visibility."""
        url = ""
        try:
            dialog = await _confirm_published(page, 120000)
            video_id = video_id or await _video_id(page, "ytcp-video-share-dialog")
            if not video_id:
                raise PublishUnconfirmed("已点 YouTube 发布，但没拿到视频链接")
            url = f"https://www.youtube.com/watch?v={video_id}"
            actual = await _wait_visibility(page, video_id, self.visibility, self.process_timeout_s)
        except PublishUnconfirmed:
            raise
        except Exception as exc:  # Publish was pressed: whatever broke, the video may be out
            raise PublishUnconfirmed(f"已点 YouTube 发布，核对时出错（{type(exc).__name__}）", url) from exc
        youtube_logger.info(_msg("🔎", f"Studio 列表核对 {video_id}: {actual or '未找到'}（弹窗 {dialog}）"))
        if actual.lower() != self.visibility.lower():
            raise PublishUnconfirmed(f"已点 YouTube 发布，但 Studio 列表显示为 {actual or '未找到'}（视频 {video_id}）", url)
        return url

    async def _declare_altered_content(self, page: Page) -> None:
        yes = page.locator("tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_YES']").first
        if not (await yes.count() and await yes.is_visible()):
            await _click_if_present(page, "#toggle-button", 6000)
            await page.wait_for_timeout(1000)
        if not await yes.count():
            raise RuntimeError("未找到 YouTube「Altered content: Yes」，拒绝发布")
        await yes.scroll_into_view_if_needed()
        await yes.click()
        for _ in range(16):
            if await _radio_checked(yes):
                youtube_logger.info(_msg("🤖", "已声明 Altered content: Yes"))
                return
            await page.wait_for_timeout(500)
        raise RuntimeError("YouTube Altered content 未选中「Yes」，拒绝发布")

    async def upload(self, playwright: Playwright) -> None:
        browser = await playwright.chromium.launch(
            headless=self.headless, channel="chrome",
            proxy={"server": YT_PROXY} if YT_PROXY else None,
        )
        context = await browser.new_context(storage_state=self.account_file)
        context = await set_init_script(context)
        page = await context.new_page()
        page.set_default_timeout(60000)

        youtube_logger.info(_msg("🎬", f"开始上传: {Path(self.file_path).name}"))
        await page.goto(UPLOAD_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        if "accounts.google.com" in page.url or "signin" in page.url.lower():
            await browser.close()
            raise RuntimeError("YouTube 登录态失效，请重新执行 login")

        # 1) 选择视频文件
        file_input = page.locator('input[type="file"]').first
        await file_input.wait_for(state="attached", timeout=60000)
        await file_input.set_input_files(self.file_path)

        # 2) 等详情对话框
        await page.locator("#title-textarea").wait_for(state="visible", timeout=120000)

        await _assert_no_verification(page)
        # 3) 标题
        youtube_logger.info(_msg("✍️", "填写标题"))
        await _fill_editable(page, "#title-textarea #textbox", self.title[:100])

        # 4) 简介
        if self.description.strip():
            youtube_logger.info(_msg("✍️", "填写简介"))
            await _fill_editable(page, "#description-textarea #textbox", self.description)

        # 5) 封面（处理到一定进度才允许传，失败不致命）
        if self.thumbnail_path and Path(self.thumbnail_path).exists():
            try:
                thumb_input = page.locator(
                    "#file-loader input[type='file'], ytcp-thumbnail-uploader input[type='file']"
                ).first
                await thumb_input.wait_for(state="attached", timeout=20000)
                await thumb_input.set_input_files(self.thumbnail_path)
                await page.wait_for_timeout(2000)
                youtube_logger.info(_msg("🖼️", "封面已上传"))
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"封面上传跳过（不影响发布）: {exc}"))

        # 6) 加入播放列表（连载/系列追更）。弹窗务必关闭，否则挡住后续步骤。
        if self.playlist:
            try:
                await _click_if_present(
                    page, "#basics ytcp-text-dropdown-trigger, ytcp-video-metadata-playlists ytcp-dropdown-trigger", 8000)
                await page.wait_for_timeout(1200)
                existing = page.locator(
                    f"tp-yt-paper-checkbox:has-text('{self.playlist}'), "
                    f"ytcp-checkbox-group:has-text('{self.playlist}')").first
                if await existing.count():
                    await existing.click()
                else:
                    if await _click_if_present(page, "ytcp-button:has-text('New playlist'), ytcp-button:has-text('创建播放列表')", 4000):
                        await page.wait_for_timeout(800)
                        await _click_if_present(page, "tp-yt-paper-item:has-text('New playlist'), tp-yt-paper-item:has-text('新建播放列表')", 3000)
                        title_box = page.locator("ytcp-playlist-metadata-editor #textbox, #create-playlist-form #textbox").first
                        if await title_box.count():
                            await title_box.click()
                            await title_box.type(self.playlist, delay=6)
                            await _click_if_present(page, "ytcp-button#create-button, tp-yt-paper-dialog ytcp-button:has-text('Create'), tp-yt-paper-dialog ytcp-button:has-text('创建')", 4000)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"播放列表处理跳过（不影响发布）: {exc}"))
            finally:
                await _click_if_present(page, "ytcp-playlist-dialog #save-button, ytcp-button:has-text('Done'), ytcp-button:has-text('完成')", 3000)
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(600)

        # 7) 受众：非儿童向（必填）
        try:
            await _answer_not_for_kids(page)
        except RuntimeError:
            await browser.close()
            raise

        # 8) 标签（“显示更多”里）
        if self.tags:
            try:
                await _click_if_present(page, "#toggle-button", 6000)
                await page.wait_for_timeout(800)
                tag_input = page.locator("#tags-container #text-input, ytcp-form-input-container#tags-container input").first
                await tag_input.click()
                await tag_input.type(",".join(self.tags)[:500] + ",", delay=4)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"标签填写跳过（不影响发布）: {exc}"))

        if self.altered_content:
            await self._declare_altered_content(page)

        # 8.5) 慢的时候表单会重绘，进“可见性”前再核一遍必答项
        try:
            await _answer_not_for_kids(page)
        except RuntimeError:
            await browser.close()
            raise

        # 9) 连点 Next 到“可见性”步骤
        for _ in range(5):
            vis = page.locator("tp-yt-paper-radio-button[name='PUBLIC']")
            if await vis.count() and await vis.first.is_visible():
                break
            if not await _click_if_present(page, "#next-button", 6000):
                await page.wait_for_timeout(1200)
            await page.wait_for_timeout(1000)

        # 10) 可见性
        youtube_logger.info(_msg("🌐", f"设置可见性 = {self.visibility}"))
        await _click_if_present(page, f"tp-yt-paper-radio-button[name='{VISIBILITY[self.visibility]}']", 10000)
        radio = page.locator(f"tp-yt-paper-radio-button[name='{VISIBILITY[self.visibility]}']").first
        if not (await radio.count() and await _radio_checked(radio)):
            await browser.close()
            raise RuntimeError(f"YouTube 可见性未选中 {self.visibility}，拒绝发布")

        # 10.5) 关键：等上传真正传完再发布。浏览器上传靠窗口开着传，
        #       传到一半就点发布+关浏览器 = 上传被掐断卡在中途（如 76%）。
        youtube_logger.info(_msg("📤", "等待上传完成（传完才发布）…"))
        if self.regular:
            if not await _wait_upload_complete(page, math.ceil(self.upload_timeout_s / 5)):
                await browser.close()
                raise RuntimeError(f"YouTube 上传在 {math.ceil(self.upload_timeout_s / 60)} 分钟内没有传完，未发布")
        else:
            await _wait_upload_complete(page)

        await _assert_no_verification(page)
        video_id = await _video_id(page)
        # 11) 发布
        await page.wait_for_timeout(1200)
        if not await _click_if_present(page, "#done-button", 15000):
            await browser.close()
            raise RuntimeError("未找到 YouTube 发布按钮（上传可能未完成），未发布")
        regular_url = await self._confirm_regular(page, video_id) if self.regular else ""
        confirmed = bool(regular_url) or await _confirm_published(page, 45000)
        if not confirmed:
            # 没看到弹窗不代表没发：以 Studio 内容列表里的实际可见性为准
            actual = await _studio_visibility(page, video_id)
            youtube_logger.info(_msg("🔎", f"Studio 列表核对 {video_id or '?'}: {actual or '未找到'}"))
            if actual.lower() == self.visibility.lower():
                confirmed = True
            elif actual:
                await browser.close()
                raise RuntimeError(f"已点 YouTube 发布，但 Studio 显示为 {actual}（视频 {video_id}）：未确认，不要重发，请到 YouTube Studio 核对")
        if not confirmed:
            await browser.close()
            raise RuntimeError("已点 YouTube 发布但没看到发布确认，视频可能停在草稿：未确认，不要重发，请到 YouTube Studio 核对")
        else:
            await page.wait_for_timeout(1500)
            video_url = regular_url or (f"https://youtube.com/shorts/{video_id}" if video_id else "")
            try:
                link = page.locator("a[href*='youtu.be'], a[href*='watch?v=']").first
                if not video_url and await link.count():
                    video_url = await link.get_attribute("href") or ""
            except Exception:
                pass
            self.video_url = video_url
            await _click_if_present(page, "ytcp-button:has-text('Close'), ytcp-button:has-text('关闭'), #close-button", 8000)
            youtube_logger.success(_msg("🥳", f"发布完成（{self.visibility}）{(' ' + video_url) if video_url else ''}"))

        # 刷新 cookie
        try:
            await context.storage_state(path=self.account_file)
        except Exception:
            pass
        await page.wait_for_timeout(2000)
        await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
