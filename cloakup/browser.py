"""Browser session on CloakBrowser: launch, observe, and act like a person.

Every pointer/keyboard action goes through CloakBrowser's humanized Playwright
API (``humanize=True``): locator clicks scroll with wheel bursts, travel along
Bezier curves, aim at a realistic point and pass a hit-target check; typing has
per-key timing and occasional self-corrected typos. This module adds what the
humanize layer doesn't decide: *when* to act (via ``Pacer``), dwelling on new
pages, idle mouse drift, and free scrolling.
"""

from __future__ import annotations

import asyncio
import os
import json
import logging
import random
import re
import time
from typing import Any, Optional

from .access import frame_risk_notice, pick_risk, risk_scripts
from .config import BrowserConfig, PacingConfig
from .logbook import log as event_log
from .observe import Observation, build_observation, observe_script
from .pacing import Pacer, lognormal
from .sourcing_platform import adapter_for_url, adapter_of

log = logging.getLogger("cloakup")

ACTION_TIMEOUTS = {"click":45,"type":60,"navigate":60}
TYPING_TIMEOUT_MAX = 300

WHEEL_NOTCH_PX = 100
# 跳转前取出一闪提示记录器的总时限（秒）：慢的隔离环境不能吃掉跳转的超时（11-28 外挂警告加固 Fix round 2）。
RISK_FLASH_BUDGET = 6


def typing_timeout(text: str) -> float:
    """输入一段文字的时限（秒）：拟人输入逐字进行，超过 60 字后按字数放宽，有上限；不影响打字速度（12-23 现场：236 字的回复没打完就撞上固定 60 秒）。"""
    return min(TYPING_TIMEOUT_MAX,ACTION_TIMEOUTS["type"]+0.6*max(0,len(text)-60))


def typing(text: str, fn):
    """把这段文字的时限记在动作函数上，`_act` 执行时取用。"""
    fn.timeout=typing_timeout(text)
    return fn


class BrowserSession:
    def __init__(self, cfg: BrowserConfig, pacing: PacingConfig, max_elements: int = 220) -> None:
        self.cfg = cfg
        self.pacer = Pacer(pacing)
        self.max_elements = max_elements
        self.context: Any = None
        self.page: Any = None
        self.last_obs: Optional[Observation] = None
        self._notes: list[str] = []
        self._observed_frames: dict[str, Any] = {}

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        from cloakbrowser import launch_persistent_context_async

        kwargs: dict[str, Any] = dict(
            headless=self.cfg.headless,
            humanize=True,
            human_preset=self.cfg.human_preset,
            # Bound pointer sampling overhead in remote/headed Docker sessions.
            # Keep the native humanized trajectory and timing, with fewer frames.
            human_config={"mouse_max_steps":24,"idle_between_actions":False},
        )
        if self.cfg.proxy:
            kwargs["proxy"] = self.cfg.proxy
            kwargs["geoip"] = self.cfg.geoip
        if self.cfg.locale:
            kwargs["locale"] = self.cfg.locale
        if self.cfg.timezone:
            kwargs["timezone"] = self.cfg.timezone
        if self.cfg.license_key:
            kwargs["license_key"] = self.cfg.license_key
        if self.cfg.extra_args:
            kwargs["args"] = list(self.cfg.extra_args)
        if self.cfg.display:
            kwargs["env"] = {**os.environ, "DISPLAY": self.cfg.display}

        self.context = await launch_persistent_context_async(self.cfg.profile_dir, **kwargs)
        self._log_version()
        self.context.on("page", self._on_new_page)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        if '--restore-last-session' in self.cfg.extra_args:
            for _ in range(10):
                is_url = adapter_of(self).access.is_url
                restored = [p for p in self.context.pages if is_url(p.url)]
                if restored:
                    self.page = restored[0]
                    break
                await asyncio.sleep(.2)
        # 12-02：恢复的标签页里前台可能是别的页（空白页、候选人详情页）；后台标签页不跑动画帧，Playwright 等不到元素稳定，
        # 点击会超时、单页应用可能卡在加载。把要驱动的页面切到前台；切不了不影响启动。
        await self._bring_page_to_front()

    def _log_version(self) -> None:
        # 12-24 issue #86：每次启动记下浏览器版本，便于对照“换版本”和“出问题”的时间。读不出不影响启动。
        try:
            import cloakbrowser
            version = getattr(getattr(self.context, "browser", None), "version", None) or cloakbrowser.binary_info().get("version")
            event_log("state", type="browser_started", platform=getattr(self, "platform", None), version=version,
                      package=cloakbrowser.__version__, auto_update=os.environ.get("CLOAKBROWSER_AUTO_UPDATE") or "default")
        except Exception as exc:
            log.debug("browser version unavailable: %s", exc)

    async def _bring_page_to_front(self) -> None:
        front = getattr(self.page, "bring_to_front", None)
        if front is None:return
        try:
            await asyncio.wait_for(front(), timeout=5)
        except Exception as exc:  # 页面已关闭或浏览器忙：不阻塞启动
            log.debug("bring_to_front failed: %s", exc)

    async def close(self) -> None:
        if self.context is not None:
            try:
                await self.context.close()
            except Exception:  # browser may already be gone
                pass
            self.context = None

    def _on_new_page(self, page: Any) -> None:
        # target=_blank links and popups: follow them like a person would.
        self.page = page
        self._notes.append("打开了新标签页,已切换到新标签页。")

    # ---------------------------------------------------------------- observation
    async def observe(self, screenshot: bool = True, text_limit: int = 3500) -> Observation:
        page = self.page
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        world = getattr(page, "_stealth_world", None)
        if world is None:
            # New tab not humanized yet -- give the context patch a moment.
            await asyncio.sleep(0.5)
            world = getattr(page, "_stealth_world", None)
        if world is None:
            raise RuntimeError("isolated world unavailable (humanize layer not attached)")
        from .dom_reader import read_dom
        # 按页面所属平台选风险检查与弹窗脚本（猎聘排除首页常驻公告、带上弹窗状态）；BOSS 和不认识的页面用通用脚本（11-29 猎聘第 2 批 Task 7）。
        access = getattr(adapter_for_url(str(getattr(page, "url", "") or "")), "access", None)
        script = observe_script(self.max_elements, text_limit, access)
        raw = await read_dom(page,script,timeout=15)
        self._observed_frames = {}
        # Business apps often keep navigation in the main page and their actual
        # form/list in a same-origin iframe. Reuse CloakBrowser's isolated worlds
        # so observing child frames follows the same no-DOM-mutation contract.
        human = getattr(world, "_human", None)
        if human is not None:
            for i, frame in enumerate(getattr(page, "frames", [])[:9]):
                if frame == page.main_frame or re.search(r"captcha|challenges\.cloudflare|turnstile|hcaptcha", frame.url, re.I):
                    continue
                try:
                    child = await asyncio.wait_for(human.worlds.evaluate(frame._impl_obj, script), timeout=10)
                    key = f"frame_{i}"
                    self._observed_frames[key] = frame
                    for el in child.get("elements", []):
                        el.update(frame_key=key, frame_url=frame.url)
                    raw["elements"].extend(child.get("elements", []))
                    raw["total"] += child.get("total", 0)
                    raw["textLen"] += child.get("textLen", 0)
                    raw["text"] += f"\n[内嵌页面 {frame.url}]\n" + child.get("text", "")
                    raw["challenge"].extend(child.get("challenge", []))
                    # 风险提示只认平台提示位置；简历、详情、预览类内嵌页里的文字不算（11-28 终审）。
                    raw["risk_notice"] = pick_risk(raw.get("risk_notice"), frame_risk_notice(frame.url, child))
                    raw["risk_flash"] = pick_risk(raw.get("risk_flash"), frame_risk_notice(frame.url, child, "risk_flash"))
                except Exception as exc:
                    self._notes.append(f"内嵌页面暂不可读: {frame.url} ({type(exc).__name__})")
        raw["elements"] = raw["elements"][: self.max_elements]
        raw["text"] = raw["text"][:text_limit]
        obs = build_observation(raw)
        obs.notes, self._notes = self._notes, []
        if screenshot:
            try:
                # caret="initial": Playwright's default caret hiding writes inline
                # styles onto inputs, a DOM mutation page scripts can observe.
                obs.screenshot = await page.screenshot(type="jpeg", quality=55, scale="css", caret="initial",
                                                       animations="allow")
            except Exception as exc:
                log.debug("screenshot failed: %s", exc)
        self.last_obs = obs
        return obs

    async def text_contains(self, needle: str) -> bool:
        """Whole-page text search, in the isolated world (no 3,500-char cap)."""
        expr = f"(document.body ? document.body.innerText : '').includes({json.dumps(needle)})"
        if bool(await asyncio.wait_for(self.page._stealth_world.evaluate(expr), timeout=10)):
            return True
        human = getattr(self.page._stealth_world, "_human", None)
        if human is not None:
            for frame in getattr(self.page, "frames", []):
                if frame == self.page.main_frame:
                    continue
                try:
                    if await asyncio.wait_for(human.worlds.evaluate(frame._impl_obj, expr), timeout=5):
                        return True
                except Exception:
                    continue
        return False

    async def idle(self) -> None:
        """A small unprompted mouse drift, so replays don't move in lockstep."""
        await self._idle_move()

    def element(self, index: int) -> Any:
        """Locator for an element from the latest observation."""
        if self.last_obs is None:
            raise ValueError("no observation yet")
        el = self.last_obs.find(index)
        if el is None:
            raise ValueError(f"element [{index}] not in the latest observation")
        key = el.raw.get("frame_key")
        owner = self._observed_frames.get(key) if key else self.page
        if owner is None:
            raise ValueError("目标内嵌页面已变化，请重新观察")
        return owner.locator(el.css).first, el

    # -------------------------------------------------------------------- actions
    async def _settle(self, url_before: str) -> None:
        """Wait for the result of an action; dwell on the page if it navigated."""
        await asyncio.sleep(random.uniform(0.4, 1.0))
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        await self._install_risk_recorder()
        if self.page.url != url_before:
            try:
                await self.page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:
                pass
            await self.dwell_on_page()

    async def _install_risk_recorder(self) -> None:
        """11-28 外挂警告加固 A：页面跳转、刷新后在隔离环境里重新挂上只读的风险提示记录器（access.RISK_RECORDER_JS，已挂过的直接返回）。
        挂不上只记一次日志，照常继续：退回到只在每次检查时看提示。"""
        from .dom_reader import read_dom
        adapter = adapter_for_url(str(getattr(self.page, "url", "") or ""))
        if adapter is None:
            return
        try:
            await read_dom(self.page, risk_scripts(adapter.access.host_pattern, getattr(adapter.access, "risk_exclude", ""))[1], timeout=5)
        except Exception as exc:
            if not getattr(self, "_risk_recorder_failed", False):
                self._risk_recorder_failed = True
                from .logbook import log
                log("state", type="risk_recorder", step="install_failed", actor="system", reason=type(exc).__name__)

    async def read_risk_flash(self) -> Optional[str]:
        """Fix round 1：只读取出主页面和内嵌页里一闪提示记录器的缓冲（access.RISK_FLASH_JS，没挂就挂上），返回风险词（硬风控优先）或 None。
        不是页面操作，不计预算；读不到当作没有（退回只在检查时看）。"""
        from .dom_reader import read_dom
        page = self.page
        adapter = adapter_for_url(str(getattr(page, "url", "") or ""))
        if adapter is None:
            return None
        flash_js = risk_scripts(adapter.access.host_pattern, getattr(adapter.access, "risk_exclude", ""))[0]  # 猎聘排除首页常驻公告区域（11-29 第 2 批）
        words = []
        deadline = time.monotonic() + RISK_FLASH_BUDGET
        def left() -> float:
            return deadline - time.monotonic()
        try:
            words.append(await asyncio.wait_for(read_dom(page, flash_js, timeout=5), timeout=max(0.01, left())))
        except Exception:
            pass
        human = getattr(getattr(page, "_stealth_world", None), "_human", None)
        if human is not None:
            for frame in getattr(page, "frames", [])[:9]:
                if left() <= 0:
                    break
                if frame == page.main_frame or re.search(r"captcha|challenges\.cloudflare|turnstile|hcaptcha", frame.url, re.I):
                    continue
                try:
                    words.append(frame_risk_notice(frame.url, {"risk_flash": await asyncio.wait_for(human.worlds.evaluate(frame._impl_obj, flash_js), timeout=min(5, max(0.01, left())))}, "risk_flash"))
                except Exception:
                    continue
        return pick_risk(*words)

    async def dwell_on_page(self) -> None:
        """Spend a human amount of time 'reading' a fresh page, drifting the mouse."""
        try:
            text_len = await asyncio.wait_for(
                self.page._stealth_world.evaluate("document.body ? document.body.innerText.length : 0"),
                timeout=5,
            )
        except Exception:
            text_len = 500
        total = self.pacer.reading_time(int(text_len or 0))
        remaining = total
        while remaining > 0:
            chunk = min(remaining, lognormal(1.6, 0.4, 0.6, 3.5))
            await asyncio.sleep(chunk)
            remaining -= chunk
            if remaining > 0 and random.random() < self.pacer.cfg.idle_move_chance:
                await self._idle_move()

    async def _idle_move(self) -> None:
        vp = self.page.viewport_size or {"width": 1280, "height": 720}
        x = random.uniform(0.15, 0.85) * vp["width"]
        y = random.uniform(0.2, 0.8) * vp["height"]
        try:
            await asyncio.wait_for(self.page.mouse.move(x, y), timeout=3)  # humanized; idle drift must never block work
        except Exception:
            pass

    async def _act(self, kind: str, fn) -> None:
        started=time.monotonic()
        await self.pacer.before_action(kind)
        native_started=time.monotonic();url_before=self.page.url
        completed=False
        try:
            await asyncio.wait_for(fn(),timeout=getattr(fn,"timeout",None) or ACTION_TIMEOUTS.get(kind,45))
            completed=True
        finally:
            self.pacer.mark_action()
            self.last_action_timing={'kind':kind,'pacing_ms':round((native_started-started)*1000),
                'native_ms':round((time.monotonic()-native_started)*1000),'completed':completed}
        settle_started=time.monotonic()
        await self._settle(url_before)
        self.last_action_timing['settle_ms']=round((time.monotonic()-settle_started)*1000)

    async def click(self, index: int) -> str:
        loc, el = self.element(index)
        await self._act("click", lambda: loc.click(timeout=15000))
        return f'clicked [{index}] "{el.label}"'

    async def hover(self, index: int) -> str:
        loc, el = self.element(index)
        await self._act("hover", lambda: loc.hover(timeout=15000))
        return f'hovered [{index}] "{el.label}"'

    async def type_text(self, index: int, text: str, clear: bool = True, submit: bool = False) -> str:
        loc, el = self.element(index)

        async def go() -> None:
            if clear:
                await loc.fill(text, timeout=20000)  # humanized: clears, then types per key
            else:
                await loc.click(timeout=15000)
                await self.page.keyboard.type(text)
            if submit:
                await asyncio.sleep(lognormal(0.5, 0.4, 0.2, 1.5))
                await self.page.keyboard.press("Enter")

        await self._act("type", typing(text, go))
        return f'typed into [{index}] "{el.label}"' + (" and pressed Enter" if submit else "")

    async def select_option(self, index: int, option: str) -> str:
        loc, el = self.element(index)

        async def go() -> None:
            try:
                await loc.select_option(label=option, timeout=10000)
            except Exception:
                await loc.select_option(value=option, timeout=10000)

        await self._act("select", go)
        return f'selected "{option}" in [{index}]'

    async def press_key(self, key: str) -> str:
        await self._act("key", lambda: self.page.keyboard.press(key))
        return f"pressed {key}"

    async def click_at(self, x: float, y: float) -> str:
        await self._act("click", lambda: self.page.mouse.click(x, y))
        return f"clicked at ({x:.0f},{y:.0f})"

    async def scroll(self, direction: str, amount: str) -> str:
        vp = self.page.viewport_size or {"width": 1280, "height": 720}
        frac = {"small": 0.3, "half": 0.5, "page": 0.85}.get(amount, 0.5)
        px = vp["height"] * frac * random.uniform(0.85, 1.15)
        sign = 1 if direction == "down" else -1

        async def go() -> None:
            # Pointer over the content first: wheel events go where the mouse is.
            await self.page.mouse.move(random.uniform(0.3, 0.7) * vp["width"],
                                       random.uniform(0.35, 0.65) * vp["height"])
            notches = max(1, round(px / WHEEL_NOTCH_PX))
            for i in range(notches):
                await self.page.mouse.wheel(0, sign * WHEEL_NOTCH_PX)
                # accelerate -> cruise -> decelerate
                edge = min(i, notches - 1 - i)
                await asyncio.sleep(random.uniform(0.05, 0.09) if edge >= 2 else random.uniform(0.09, 0.18))

        await self._act("scroll", go)
        return f"scrolled {direction} ({amount})"

    async def navigate(self, url: str) -> str:
        async def go() -> None:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=45000)

        await asyncio.wait_for(self._act("navigate", go), timeout=75)  # include humanized wrapper and settle
        return f"navigated to {self.page.url}"

    async def go_back(self) -> str:
        await self._act("navigate", lambda: self.page.go_back(wait_until="domcontentloaded", timeout=30000))
        return f"went back to {self.page.url}"

    async def wait(self, seconds: float) -> str:
        await asyncio.sleep(max(0.5, min(30.0, seconds)))
        return f"waited {seconds:.1f}s"
