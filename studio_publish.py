"""Publisher Studio entry point (fork addition).

One job per run, read as JSON from stdin; one JSON result printed as the last stdout line.
Runs the upstream uploaders in per-account Chrome profiles (``SAU_PROFILE_ROOT`` is required).

    {"action": "publish", "platform": "douyin|tiktok|youtube|instagram|facebook|x|channels", "account": "pets",
     "video": "/abs/clip.mp4", "title": "...", "description": "...", "tags": ["a"],
     "visibility": "private", "ai": true, "timeout_s": 1800, "page": "Facebook Page name"}

X takes the title and description as one post text; ``video`` is optional there and ``images``
(up to 4 absolute paths) may replace it. ``reply`` (X only) is posted as the first reply 1–3
minutes later; the result then also carries ``reply_url``, or ``reply_error`` when the post went
out but the reply did not (never a reason to repost).
``location`` (Douyin only) picks the 位置 entry whose name matches exactly; the result then carries
``location`` (the name chosen) or ``location_error``. A missing location never blocks the post.
``youtube_kind`` (YouTube only): "video" publishes a regular video instead of a Short. It waits
``upload_timeout_s`` for the whole file and ``process_timeout_s`` for Studio's list to show it with
the chosen visibility, and returns a watch?v= link (also on PUBLISH_UNCONFIRMED when known).
    {"action": "login", "platform": "youtube", "account": "pets"}
    {"action": "login_qr", "platform": "channels", "account": "a1", "qr_file": "/abs/qr.json"}
      (视频号 only: off-screen login whose QR is written to qr_file for scanning from another screen)

Result: {"ok": bool, "code": "PUBLISHED|PUBLISH_UNCONFIRMED|LOGIN_REQUIRED|VERIFY_REQUIRED|
FAILED|BAD_REQUEST|LOGGED_IN", "message": str, "url": str|null}. ``PUBLISH_UNCONFIRMED`` means the
post may exist: check the platform, never repost automatically.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

PLATFORMS = ("douyin", "tiktok", "youtube", "instagram", "facebook", "x", "channels")
LOGIN_URLS = {
    "douyin": "https://creator.douyin.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload?lang=en",
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/",
    "facebook": "https://business.facebook.com/latest/composer/",
    "x": "https://x.com/home",
    "channels": "https://channels.weixin.qq.com/platform",
}
LOGIN_HINT = re.compile(r"登录态失效|cookie|login|Log in|未登录|sign ?in", re.I)
UNCONFIRMED_HINT = re.compile(r"未确认|不要重发|勿重复|待查询|submission_unknown|已提交")


def account_file(platform: str, account: str) -> Path:
    """Upstream keys accounts by a cookie-file path; with profiles only its stem is used."""
    safe = re.sub(r"[^\w.-]", "_", account)
    return Path(os.environ["SAU_PROFILE_ROOT"]) / f"{platform}_{safe}.json"


def caption(job: dict) -> str:
    return "\n".join(part for part in (job.get("title", "").strip(), job.get("description", "").strip()) if part)


def _youtube_regular(job: dict) -> dict:
    """Uploader options of a regular YouTube video; a Short (the default) takes none."""
    if job.get("youtube_kind") != "video":
        return {}
    return {"regular": True, "upload_timeout_s": float(job.get("upload_timeout_s") or 1800),
            "process_timeout_s": float(job.get("process_timeout_s") or 900)}


async def publish(job: dict) -> dict:
    platform, file = job["platform"], account_file(job["platform"], job["account"])
    private, ai = job.get("visibility") == "private", bool(job.get("ai"))
    tags = [t.lstrip("#") for t in job.get("tags") or [] if t.strip("# ")]
    video = str(Path(job["video"]).resolve()) if job.get("video") else None
    if platform == "douyin":
        from uploader.douyin_uploader.main import DouYinVideo

        app = DouYinVideo(job["title"], video, tags, 0, str(file), desc=job.get("description", ""),
                          declaration="内容由AI生成" if ai else None,
                          visibility="private" if private else "public",
                          location=job.get("location") or None)
        await app.douyin_upload_video()
        return {"url": None, "location": app.location_set, "location_error": app.location_error}
    if platform == "tiktok":
        from uploader.tk_uploader.main_chrome import TiktokVideo

        app = TiktokVideo(caption(job), video, tags, 0, str(file),
                          visibility="private" if private else "public", ai_generated=ai)
        await app.main()
        return {"url": f"https://www.tiktok.com/video/{app.video_id}" if app.video_id else None}
    if platform == "youtube":
        from uploader.youtube_uploader.main import YouTubeVideo

        app = YouTubeVideo(job["title"], video, tags, str(file), description=job.get("description", ""),
                           visibility="private" if private else "public", altered_content=ai,
                           **_youtube_regular(job))
        await app.main()
        return {"url": app.video_url or None}
    if platform == "instagram":
        from uploader.meta_uploader.insgraph_uploader.main import InstagramUploader

        result_file = Path(os.environ["SAU_PROFILE_ROOT"]) / "results" / f"instagram-{os.getpid()}.json"
        app = InstagramUploader(str(file), title=job["title"], description=job.get("description", ""),
                                tags=tags, video_file=video, ai_label=ai, result_file=result_file)
        result = await app.upload()
        return {"url": result.get("post_url")}
    if platform == "facebook":
        # A Facebook Page Reel through Meta Business Suite (Pages have no private posts).
        from uploader.meta_uploader.facebook_page_uploader.main import MetaBusinessUploader

        result_file = Path(os.environ["SAU_PROFILE_ROOT"]) / "results" / f"facebook-{os.getpid()}.json"
        app = MetaBusinessUploader("facebook-page", str(file), title=job["title"],
                                   description=job.get("description", ""), tags=tags, video_file=video,
                                   page_name=job.get("page") or None, result_file=result_file)
        result = await app.upload()
        page_id, content_id = result.get("page_id"), result.get("content_id")
        return {"url": f"https://business.facebook.com/latest/posts/published_posts?asset_id={page_id}"
                if page_id else None, "content_id": content_id}
    if platform == "x":
        from uploader.x_uploader.main import XPost

        app = XPost(caption(job), str(file), media=job.get("images") or ([video] if video else []),
                    reply=job.get("reply") or "")
        await app.main()
        return {"url": app.url, "reply_url": app.reply_url, "reply_error": app.reply_error}
    if platform == "channels":
        # 微信视频号 (upstream tencent_uploader): the title is also the short title; the uploader
        # always marks the video 含AI生成内容, and the web form has no private option.
        from uploader.tencent_uploader.main import TencentVideo

        app = TencentVideo(job["title"], video, tags, 0, str(file), desc=job.get("description", ""))
        await app.main()
        return {"url": None}
    raise ValueError(f"unsupported platform: {platform}")


async def login(job: dict) -> dict:
    """Open the account's profile on the platform; done when the owner closes its windows.

    On macOS closing the last window leaves Chrome running, so the run also ends once no page is
    left open, then closes the browser itself so the profile is written and unlocked. Closing the
    window is not proof of a login (2026-11-23: 视频号 still showed its login page and every waiting
    video then failed), so platforms with a check open the profile again, off-screen, and look.
    Returns {"signed_in": True|False|None, "message": str}; None means the platform has no check.
    """
    from utils.profile_browser import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(storage_state=str(account_file(job["platform"], job["account"])))
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(LOGIN_URLS[job["platform"]])
        closed = asyncio.Event()
        context.on("close", lambda *_: closed.set())
        while not closed.is_set() and context.pages:
            await asyncio.sleep(1)
        if not closed.is_set():
            await browser.close()
    check = LOGIN_CHECKS.get(job["platform"])
    if not check:
        return {"signed_in": None, "message": "login window closed (no login check for this platform)"}
    os.environ["SAU_HIDE_WINDOW"] = "1"
    try:
        return await check(job)
    except Exception as error:  # noqa: BLE001 — a failed look is not proof of a lost login
        return {"signed_in": None, "message": f"登录核对没有完成（{type(error).__name__}），按原样恢复队列"}


async def _open_checked(job: dict, url: str, settle_ms: int = 3000):
    """Open the account's profile off-screen on `url`; returns (playwright manager, browser, page)."""
    from utils.profile_browser import async_playwright

    manager = async_playwright()
    playwright = await manager.__aenter__()
    browser = await playwright.chromium.launch()
    try:
        context = await browser.new_context(storage_state=str(account_file(job["platform"], job["account"])))
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, timeout=90000, wait_until="domcontentloaded")
        await page.wait_for_timeout(settle_ms)
        return manager, browser, page
    except BaseException:
        await browser.close()
        await manager.__aexit__(None, None, None)
        raise


async def _url_check(job: dict, url: str, logged_out, name: str, settle_ms: int = 3000) -> dict:
    manager, browser, page = await _open_checked(job, url, settle_ms)
    try:
        if await logged_out(page):
            return {"signed_in": False, "message": f"{name}仍显示登录页，登录没有生效"}
        return {"signed_in": True, "message": f"{name}后台已登录"}
    finally:
        await browser.close()
        await manager.__aexit__(None, None, None)


async def _douyin_out(page) -> bool:
    # Same test as the uploader's cookie_auth: the upload page stays and shows no login form.
    form = await page.get_by_text("手机号登录").count() or await page.get_by_text("扫码登录").count()
    return "content/upload" not in page.url or bool(form)


async def _tiktok_out(page) -> bool:
    return "/login" in page.url


async def _youtube_out(page) -> bool:
    return "accounts.google.com" in page.url or "signin" in page.url.lower()


async def _instagram_out(page) -> bool:
    from uploader.meta_uploader.insgraph_uploader.main import _is_instagram_logged_out

    return await _is_instagram_logged_out(page)


async def _facebook_out(page) -> bool:
    from uploader.meta_uploader.facebook_page_uploader.main import _is_business_logged_out

    await page.locator("body").wait_for(state="visible", timeout=30000)
    return await _is_business_logged_out(page)


async def _x_out(page) -> bool:
    return bool(re.search(r"/(i/flow/)?login|/logout", page.url))


def _check(url: str, logged_out, name: str, settle_ms: int = 3000):
    return lambda job: _url_check(job, url, logged_out, name, settle_ms)


async def check_channels(job: dict) -> dict:
    """视频号: the same test the uploader uses before publishing (redirect to login.html)."""
    from utils.profile_browser import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            context = await browser.new_context(storage_state=str(account_file(job["platform"], job["account"])))
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("https://channels.weixin.qq.com/platform", timeout=60000, wait_until="domcontentloaded")
            try:
                await page.wait_for_url("**/login.html**", timeout=8000)
                return {"signed_in": False, "message": "视频号仍跳转到登录页，扫码没有生效"}
            except Exception:
                pass
            if any("open.weixin.qq.com/connect/qrconnect" in f.url for f in page.frames):
                return {"signed_in": False, "message": "视频号页面仍显示扫码登录框，扫码没有生效"}
            return {"signed_in": True, "message": "视频号后台已登录"}
        finally:
            await browser.close()


LOGIN_CHECKS = {
    "channels": check_channels,
    "douyin": _check("https://creator.douyin.com/creator-micro/content/upload", _douyin_out, "抖音"),
    "tiktok": _check("https://www.tiktok.com/tiktokstudio/upload?lang=en", _tiktok_out, "TikTok", 5000),
    "youtube": _check("https://studio.youtube.com/", _youtube_out, "YouTube"),
    "instagram": _check("https://www.instagram.com/", _instagram_out, "Instagram", 1000),
    "facebook": _check("https://business.facebook.com/latest/composer/", _facebook_out, "Facebook", 1000),
    "x": _check("https://x.com/home", _x_out, "X"),
}


QR_LOGIN_SECONDS = 600


def _write_state(path: str, state: dict) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump({**state, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
    os.replace(tmp, path)


async def login_qr(job: dict) -> dict:
    """视频号 login from another screen (owner 2026-11-23): the profile opens off-screen on the login
    page and its QR is written to ``qr_file`` as {"state": "qr", "qr": data URL, "scanned": bool}
    until the owner scans it (jobboard shows it). Expired codes are refreshed on the page. Ends
    with {"state": "authenticated"} or {"state": "expired"} after ten minutes, then the usual check.
    """
    from utils.profile_browser import async_playwright
    from uploader.tencent_uploader import main as tencent

    qr_file = job["qr_file"]
    os.environ["SAU_HIDE_WINDOW"] = "1"
    _write_state(qr_file, {"state": "starting"})
    signed_in = False
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            context = await browser.new_context(storage_state=str(account_file(job["platform"], job["account"])))
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(tencent.TENCENT_HOME_URL, timeout=60000, wait_until="domcontentloaded")
            try:
                await page.wait_for_url("**/login.html**", timeout=8000)
            except Exception:
                signed_in = not any("qrconnect" in f.url for f in page.frames)
            shown, issued = None, None
            deadline = time.monotonic() + QR_LOGIN_SECONDS
            while not signed_in and time.monotonic() < deadline:
                if "login.html" not in page.url and await tencent._is_tencent_login_completed(page):
                    await asyncio.sleep(tencent.TENCENT_LOGIN_SETTLE_SECONDS)
                    signed_in = await tencent._is_tencent_login_completed(page)
                    if signed_in:
                        break
                if await tencent._is_tencent_qrcode_expired(page):
                    await tencent._refresh_tencent_qrcode(page)
                    await asyncio.sleep(1)
                    shown = None
                if shown is None:
                    try:
                        shown = await tencent._extract_tencent_qrcode_src(page)
                        issued = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    except Exception:
                        shown = None
                scanned = await tencent._is_tencent_qrcode_scanned(page)
                if shown:
                    _write_state(qr_file, {"state": "qr", "qr": shown, "scanned": scanned, "issued_at": issued})
                await asyncio.sleep(3)
        finally:
            await browser.close()
    if not signed_in:
        _write_state(qr_file, {"state": "expired"})
        return {"signed_in": False, "message": "十分钟内没有完成扫码"}
    state = await check_channels(job)
    _write_state(qr_file, {"state": "authenticated" if state["signed_in"] else "expired"})
    return state


def classify(error: BaseException) -> str:
    name, text = type(error).__name__, str(error)
    if name == "VerificationRequired" or "Verify it" in text:
        return "VERIFY_REQUIRED"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)) or UNCONFIRMED_HINT.search(text):
        return "PUBLISH_UNCONFIRMED"
    if LOGIN_HINT.search(text):
        return "LOGIN_REQUIRED"
    return "FAILED"


def validate(job: dict) -> str | None:
    if not os.environ.get("SAU_PROFILE_ROOT"):
        return "SAU_PROFILE_ROOT is not set"
    if job.get("platform") not in PLATFORMS:
        return f"platform must be one of {', '.join(PLATFORMS)}"
    if not isinstance(job.get("account"), str) or not job["account"].strip():
        return "account is required"
    if job.get("action") == "login_qr" and (job.get("platform") != "channels" or not job.get("qr_file")):
        return "login_qr needs platform channels and qr_file"
    if job.get("action", "publish") == "publish":
        if job["platform"] == "x":
            media = list(job.get("images") or []) + ([job["video"]] if job.get("video") else [])
            if not (job.get("title") or job.get("description")) and not media:
                return "an X post needs text or media"
            if any(not Path(m).is_file() for m in media):
                return "media files must exist"
        elif not job.get("title") or not job.get("video") or not Path(job["video"]).is_file():
            return "title and an existing video file are required"
        if job.get("visibility", "public") not in ("public", "private"):
            return "visibility must be public or private"
    return None


async def run(job: dict) -> dict:
    problem = validate(job)
    if problem:
        return {"ok": False, "code": "BAD_REQUEST", "message": problem, "url": None}
    action = job.get("action", "publish")
    try:
        if action in ("login", "login_qr"):
            state = await (login_qr(job) if action == "login_qr" else login(job))
            if state["signed_in"] is False:
                return {"ok": False, "code": "LOGIN_REQUIRED", "message": state["message"], "url": None}
            return {"ok": True, "code": "LOGGED_IN", "message": state["message"], "url": None}
        # Publishing needs no one at the screen: keep its Chrome out of the way (login stays visible).
        os.environ["SAU_HIDE_WINDOW"] = "1"
        result = await asyncio.wait_for(publish(job), timeout=float(job.get("timeout_s") or 1800))
        out = {"ok": True, "code": "PUBLISHED", "message": "published", "url": result.get("url")}
        if job.get("location"):
            out["location"] = result.get("location")
            if result.get("location_error"):
                out["location_error"] = result["location_error"]
        if job.get("reply"):
            out["reply_url"] = result.get("reply_url")
            if result.get("reply_error"):
                out["reply_error"] = result["reply_error"]
        return out
    except BaseException as error:  # noqa: BLE001 — every failure becomes one result line
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        return {"ok": False, "code": classify(error), "message": str(error)[:500] or type(error).__name__,
                "url": getattr(error, "url", None) or None}


def main() -> int:
    try:
        job = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as error:
        job, early = {}, {"ok": False, "code": "BAD_REQUEST", "message": f"invalid JSON: {error}", "url": None}
    else:
        early = None
    result = early or asyncio.run(run(job))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
