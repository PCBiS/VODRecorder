"""앱이 직접 띄운 Chrome 하나와 그 라이브 탭 하나.

- 평소 조작(조회·이동·새로고침·화면·쿠키)은 CDP 웹소켓으로 한다. 페이지 연결은 `Page.enable`과
  `Inspector.enable`만 켜고 `Network`는 켜지 않는다(응답 본문 버퍼가 렌더러 메모리를 키운다).
- 화질 메뉴처럼 마우스·키보드가 필요할 때만 Playwright를 잠깐 붙였다 뗀다(`playwright()`).
- 144p 시험 모드는 `Fetch` 도메인으로 master playlist 응답만 고친다(Network 버퍼 없음).
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from . import browser, chzzk
from .cdp import Closed, Conn, evaluate, http_json

CHROME = "/opt/google/chrome/chrome"
PORT = 9223

# Playwright 1.65가 launch_persistent_context로 띄울 때 붙이던 인자(덤프로 확인). 6시간 시험을 이 인자로 통과했다.
# --remote-debugging-pipe 대신 포트를 쓰고, IGNORE_DEFAULT_ARGS로 빼던 것(--mute-audio, --enable-automation,
# --headless)은 넣지 않는다. --no-sandbox는 Playwright 기본값(chromiumSandbox: false)이었지만 여기 두지 않고,
# 샌드박스를 끌 때(CHROME_SANDBOX=0)만 Tab.start가 붙인다.
PW_DEFAULT_ARGS = [
    "--disable-field-trial-config", "--disable-background-networking", "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows", "--disable-back-forward-cache", "--disable-breakpad",
    "--disable-component-extensions-with-background-pages", "--disable-component-update",
    "--no-default-browser-check", "--disable-default-apps", "--disable-dev-shm-usage", "--disable-edgeupdater",
    "--disable-extensions",
    "--disable-features=AvoidUnnecessaryBeforeUnloadCheckSync,DestroyProfileOnBrowserClose,HttpsUpgrades,"
    "HttpsFirstBalancedModeAutoEnable,LensOverlay,MediaRouter,PaintHolding,ThirdPartyStoragePartitioning,"
    "AvoidCorsURLLoaderRestartOnRedirect,TcpPortRandomizationWin,OptimizationHints,NetworkTimeServiceQuerying,"
    "AimEnabled,PreconnectToSearch,msForceBrowserSignIn,msEdgeUpdateLaunchServicesPreferredVersion",
    "--enable-features=CDPScreenshotNewSurface,SkipListAccountsWithoutGaiaCookies",
    "--allow-pre-commit-input", "--disable-hang-monitor", "--disable-ipc-flooding-protection",
    "--disable-popup-blocking", "--disable-prompt-on-repost", "--disable-renderer-backgrounding",
    "--disable-updater-scheduler", "--force-color-profile=srgb", "--metrics-recording-only", "--no-first-run",
    "--password-store=basic", "--use-mock-keychain", "--no-service-autorun", "--disable-search-engine-choice-screen",
    "--unsafely-disable-devtools-self-xss-warnings", "--enable-unsafe-swiftshader", "--edge-skip-compat-layer-relaunch",
    "--disable-stack-profiler", "--disable-infobars", "--disable-sync", "--do-not-de-elevate",
]


class Tab:
    def __init__(self, profile: Path, log_dir: Path, on_dead: Callable[[str], None] | None = None, port: int = PORT):
        self.profile = profile
        self.log_dir = log_dir
        self.port = port
        self.on_dead = on_dead
        self.proc: subprocess.Popen | None = None
        self.browser: Conn | None = None
        self.page: Conn | None = None
        self.target_id: str | None = None
        self.dead: str | None = None
        self.attaches = 0          # Playwright를 붙인 횟수(붙을 때마다 JS 힙이 조금 남는다, 시험으로 확인)
        self.browser_version: str | None = None  # 띄운 Chrome이 알려 준 판(/json/version의 Browser)
        self.pin_stats: dict = {}
        self._closing = False

    # ---- 시작·종료 ----

    async def start(self, args: list[str], env: dict, sandbox: bool = True) -> None:
        """sandbox=False일 때만 --no-sandbox를 붙인다. 켰는데 샌드박스를 만들지 못하고 끝나면 browser.SandboxError."""
        self.profile.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        argv = [CHROME, *PW_DEFAULT_ARGS]
        if not sandbox:
            argv.append("--no-sandbox")
        argv += [a for a in args if a != "--no-sandbox"]
        argv += [f"--remote-debugging-port={self.port}", "--remote-debugging-address=127.0.0.1",
                 f"--user-data-dir={self.profile}", "about:blank"]
        err = open(self.log_dir / "chrome-stderr.log", "w")
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                         env=env, start_new_session=True)
        finally:
            err.close()
        ver = None
        t0 = time.monotonic()
        while time.monotonic() - t0 < 30:
            if self.proc.poll() is not None:
                raise self._start_failed(sandbox, f"Chrome이 바로 끝남(code {self.proc.returncode})")
            try:
                ver = await asyncio.to_thread(http_json, self.port, "/json/version", 2)
                break
            except Exception:
                await asyncio.sleep(0.5)
        if not ver:
            raise self._start_failed(sandbox, "Chrome 디버깅 포트가 열리지 않음")
        self.browser_version = ver.get("Browser")
        self.browser = await Conn(ver["webSocketDebuggerUrl"], on_close=lambda: self._died("browser_socket")).open()
        pages = [t for t in await asyncio.to_thread(http_json, self.port, "/json/list") if t.get("type") == "page"]
        if not pages:
            r = await self.browser.call("Target.createTarget", {"url": "about:blank"})
            pages = [{"id": r["targetId"],
                      "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/{r['targetId']}"}]
        for extra in pages[1:]:
            try:
                await self.browser.call("Target.closeTarget", {"targetId": extra["id"]})
            except Exception:
                pass
        self.target_id = pages[0]["id"]
        self.page = await Conn(pages[0]["webSocketDebuggerUrl"], on_close=lambda: self._died("page_socket")).open()
        self.page.on("Inspector.targetCrashed", lambda _: self._died("renderer_crashed"))
        self.page.on("Inspector.detached", lambda p: self._died("detached:" + str(p.get("reason"))))
        await self.page.call("Inspector.enable")
        await self.page.call("Page.enable")
        await self.page.call("Page.addScriptToEvaluateOnNewDocument", {"source": chzzk.INIT_SCRIPT})
        await self.page.call("Page.setLifecycleEventsEnabled", {"enabled": False})

    def _start_failed(self, sandbox: bool, msg: str) -> Exception:
        """샌드박스를 켰고 stderr에 샌드박스를 만들지 못한 줄이 있으면 안내가 담긴 SandboxError(원문은 넣지 않는다)."""
        if sandbox and browser.sandbox_failed(self.log_dir / "chrome-stderr.log"):
            return browser.SandboxError()
        return RuntimeError(msg)

    def _died(self, why: str) -> None:
        if self._closing or self.dead:
            return
        self.dead = why
        if self.on_dead:
            self.on_dead(why)

    def alive(self) -> bool:
        if self.dead:
            return False
        if self.proc is not None and self.proc.poll() is not None:
            self._died(f"exit {self.proc.returncode}")
            return False
        return True

    async def close(self) -> None:
        self._closing = True
        if self.browser is not None and not self.browser.closed:
            try:
                await self.browser.call("Browser.close", timeout=10)
            except Exception:
                pass
        for c in (self.page, self.browser):
            if c is not None:
                await c.close()
        if self.proc is not None:
            try:
                await asyncio.to_thread(self.proc.wait, 15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, 9)
                except OSError:
                    pass
                await asyncio.to_thread(self.proc.wait)
        self.proc = None

    # ---- 조작 ----

    async def evaluate(self, fn: str, arg: Any = None, timeout: float = 30) -> Any:
        if self.page is None or self.page.closed:
            raise Closed("no page")
        return await evaluate(self.page, fn, arg, timeout)

    async def set_cookies(self, cookies: list[dict]) -> None:
        await self.browser.call("Storage.setCookies", {"cookies": cookies})

    async def clear_cookies(self) -> None:
        await self.browser.call("Storage.clearCookies")

    async def navigate(self, url: str) -> None:
        r = await self.page.call("Page.navigate", {"url": url}, timeout=60)
        if r.get("errorText"):
            raise RuntimeError(f"navigate: {r['errorText']}")

    async def reload(self) -> None:
        await self.page.call("Page.reload", {"ignoreCache": False}, timeout=60)

    async def wait_selector(self, selector: str, timeout: float = 45) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            try:
                if await self.evaluate("(s) => !!document.querySelector(s)", selector, timeout=10):
                    return True
            except Closed:
                raise
            except Exception:
                pass
            await asyncio.sleep(1)
        return False

    async def screenshot(self, path: Path) -> None:
        r = await self.page.call("Page.captureScreenshot", {"format": "png"}, timeout=20)
        tmp = path.with_suffix(".tmp.png")
        tmp.write_bytes(base64.b64decode(r["data"]))
        tmp.replace(path)

    async def url(self) -> str:
        return await self.evaluate("location.href") or ""

    @asynccontextmanager
    async def playwright(self):
        """마우스·키보드가 필요할 때만 Playwright를 붙인다. 블록이 끝나면 드라이버째 끊는다(Chrome은 계속)."""
        from playwright.async_api import async_playwright

        self.attaches += 1
        pw = await async_playwright().start()
        try:
            b = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}", timeout=30000)
            page = None
            for ctx in b.contexts:
                for p in ctx.pages:
                    if "chzzk.naver.com" in p.url:
                        page = p
            if page is None:
                raise RuntimeError("Playwright에서 탭을 찾지 못함")
            yield page
        finally:
            try:
                await pw.stop()
            except Exception:
                pass

    # ---- 144p 시험(Fetch로 master playlist만 고침) ----

    async def pin_master(self, height: int, how: str) -> None:
        self.pin_stats = {"height": height, "how": how, "rewrites": 0, "kept": None, "errors": 0}
        stats = self.pin_stats

        async def paused(p: dict) -> None:
            rid = p["requestId"]
            try:
                url = p["request"]["url"]
                if not chzzk.MASTER_PLAYLIST.search(url) or p.get("responseStatusCode") is None:
                    await self.page.call("Fetch.continueRequest", {"requestId": rid})
                    return
                body = await self.page.call("Fetch.getResponseBody", {"requestId": rid})
                raw = base64.b64decode(body["body"]) if body.get("base64Encoded") else body["body"].encode()
                new, kept = chzzk.filter_master(raw.decode("utf-8", "replace"), height, how)
                if kept is None:
                    await self.page.call("Fetch.continueResponse", {"requestId": rid})
                    return
                stats["rewrites"] += 1
                stats["kept"] = kept
                headers = [h for h in p.get("responseHeaders") or []
                           if h["name"].lower() not in ("content-length", "content-encoding", "transfer-encoding")]
                await self.page.call("Fetch.fulfillRequest", {
                    "requestId": rid, "responseCode": p["responseStatusCode"], "responseHeaders": headers,
                    "body": base64.b64encode(new.encode()).decode()})
            except Exception as e:
                stats["errors"] += 1
                stats["last_error"] = type(e).__name__
                try:
                    await self.page.call("Fetch.continueRequest", {"requestId": rid})
                except Exception:
                    pass

        self.page.on("Fetch.requestPaused", paused)
        await self.page.call("Fetch.enable", {"patterns": [{"urlPattern": "*playlist.m3u8*", "requestStage": "Response"}]})


def cookie_list(values: dict) -> list[dict]:
    expires = int(time.time()) + 180 * 86400
    return [{"name": n, "value": v, "domain": ".naver.com", "path": "/", "secure": True, "httpOnly": True,
             "sameSite": "Lax", "expires": expires} for n, v in values.items()]


def launch_args(headless: bool, version: str | None) -> list[str]:
    # Playwright가 흉내 내던 것(viewport 1600x900, locale ko-KR)을 Chrome 인자로 맞춘다.
    # headless=new는 창 크기에서 87px을 브라우저 틀로 빼므로 창을 그만큼 키운다.
    args = [a for a in browser.launch_args(headless, True, version, False) if not a.startswith("--window-size")]
    args += ["--window-size=1600,987", "--accept-lang=ko-KR,ko"]
    args.append("--disk-cache-size=67108864")  # 영상 조각이 디스크 캐시로 쌓인다(50분 496 MB 실측). 64 MB로 묶는다
    return args
