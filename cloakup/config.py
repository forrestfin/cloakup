"""Configuration dataclasses."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Literal, Optional


# 11-28 外挂警告加固：150/1500 → 120/1000；配置只能更严。
# 11-28 警告后降强度（管理员选定低强度自动）：120/1000 → 40/250；整页跳转（navigate：打开网址、刷新、后退）另设每小时 6 次的子预算。
ACTION_BUDGET_CEILING = {"hour": 40, "day": 250, "navigate_hour": 6}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


@dataclass
class BrowserConfig:
    # A persistent profile keeps cookies, history and the fingerprint seed across
    # runs, so the site sees the same returning "person" instead of a fresh
    # incognito-looking browser every time.
    profile_dir: str = "./profiles/default"
    headless: bool = False  # some sites flag headless even with C++ patches
    proxy: Optional[str] = None  # residential proxy recommended: http://user:pass@host:port
    geoip: bool = True  # match timezone/locale/WebRTC IP to the proxy exit IP (only when proxy set)
    human_preset: Literal["default", "careful"] = "careful"
    locale: Optional[str] = None
    timezone: Optional[str] = None
    license_key: Optional[str] = field(default_factory=lambda: os.environ.get("CLOAKBROWSER_LICENSE_KEY"))
    extra_args: list[str] = field(default_factory=list)
    # 浏览器显示在哪块虚拟屏幕（X DISPLAY，如 ":100"）；None 用进程自己的 DISPLAY。12-02：每个平台一块屏幕，互不覆盖。
    display: Optional[str] = None


@dataclass
class PacingConfig:
    """Human rhythm between actions. All times in seconds."""

    # Pause before each action. The LLM's own latency counts toward it, so the
    # harness only sleeps the remainder.
    think_median: float = 1.6
    think_min: float = 0.5
    think_max: float = 6.0
    min_interval: float = 0.8
    max_actions_per_minute: int = 18
    # 11-28 第二批 D：账号每小时、每天最多多少次页面操作（点击、输入、跳转刷新、打开会话、程序滚动列表一段各计 1 次）。
    # 11-24..27 实测每天 556–1430 次、最忙一小时 404 次。可用环境变量调低，只能更严：超过上限按上限算。
    max_actions_per_hour: int = field(default_factory=lambda: _env_int("CLOAKUP_MAX_ACTIONS_PER_HOUR", ACTION_BUDGET_CEILING["hour"]))
    max_actions_per_day: int = field(default_factory=lambda: _env_int("CLOAKUP_MAX_ACTIONS_PER_DAY", ACTION_BUDGET_CEILING["day"]))
    # 11-28 警告后降强度：账号每小时最多多少次整页跳转（已计入上面的页面操作次数）；只能更严。
    max_navigations_per_hour: int = field(default_factory=lambda: _env_int("CLOAKUP_MAX_NAVIGATIONS_PER_HOUR", ACTION_BUDGET_CEILING["navigate_hour"]))
    # Dwell after a page load, proportional to the amount of visible text.
    read_chars_per_sec: float = 60.0
    read_min: float = 1.5
    read_max: float = 9.0
    # Chance per dwell slice of an idle mouse drift (people move the mouse while reading).
    idle_move_chance: float = 0.45

    def __post_init__(self) -> None:
        self.max_actions_per_hour = max(0, min(int(self.max_actions_per_hour), ACTION_BUDGET_CEILING["hour"]))
        self.max_actions_per_day = max(0, min(int(self.max_actions_per_day), ACTION_BUDGET_CEILING["day"]))
        self.max_navigations_per_hour = max(0, min(int(self.max_navigations_per_hour), ACTION_BUDGET_CEILING["navigate_hour"]))


@dataclass
class AgentConfig:
    model: str = field(default_factory=lambda: os.environ.get("CLOAKUP_MODEL") or "claude-opus-5-5")
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_steps: int = 40
    screenshots: bool = True  # send a screenshot with each observation (vision)
    max_elements: int = 220
    # Empty list = no restriction. Otherwise navigation outside these domains
    # (and their subdomains) is refused.
    allowed_domains: list[str] = field(default_factory=list)
    # Ask the operator in the terminal before clicks that look like payments,
    # orders, deletions, etc.
    confirm_sensitive: bool = True
    # Secrets the model may reference as {{secret:NAME}}; values never enter the
    # model context. Maps NAME -> value.
    secrets: dict[str, str] = field(default_factory=dict)
    trace_dir: Optional[str] = "./runs"
    # Only used when the model service can't clear old tool results server-side
    # (gateway compat level basic/minimal): once a request's input exceeds this,
    # the conversation restarts from a progress log plus the current page.
    # Restarting (rather than trimming old turns) keeps each conversation
    # append-only, which preserved thinking requires.
    context_reset_tokens: int = 60000
