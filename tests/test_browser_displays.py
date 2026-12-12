# 12-02 管理员：“两个任务，两个浏览器，不要冲突或者互相覆盖”。BOSS 与猎聘的执行浏览器原来同在一块虚拟屏幕 :99 上、都最大化，
# 窗口完全重叠，noVNC 里只能看到最上面那个（当天 BOSS 沟通页打不开要人看，却被猎聘窗口盖住）。现在每个平台一块屏幕、一个 noVNC 端口，
# 每块屏幕大小与原来相同（1440x1000），浏览器看到的屏幕不变。
import asyncio
import re
from pathlib import Path

import pytest

from cloakup import sourcing_platform as sp
from cloakup.browser import BrowserSession
from cloakup.config import BrowserConfig, PacingConfig
from cloakup.storage import Database  # 12-09 Task 2：WebSession 启动前做浏览器隔离校验，要用库

ROOT = Path(__file__).resolve().parents[1]


def test_each_platform_has_its_own_display_and_vnc():
    adapters = sp.registered()
    assert (sp.adapter_for('boss').display, sp.adapter_for('boss').vnc_port) == (':99', 5900)
    assert (sp.adapter_for('liepin').display, sp.adapter_for('liepin').vnc_port) == (':100', 5901)
    assert len({a.display for a in adapters}) == len(adapters) and len({a.vnc_port for a in adapters}) == len(adapters)


def test_container_runs_one_screen_and_local_vnc_per_platform_and_publishes_only_the_workbench():
    # 12-02 管理员：画面和工作台一个端口；容器只对外映射工作台端口，VNC 只监听容器内本机，不再单独起 noVNC。
    conf = (ROOT / 'docker' / 'supervisord.conf').read_text()
    compose = (ROOT / 'compose.yaml').read_text()
    dockerfile = (ROOT / 'Dockerfile').read_text()
    for a in sp.registered():
        assert re.search(r'Xvfb ' + re.escape(a.display) + r' -screen 0 1440x1000x24\b', conf), a.platform
        assert re.search(r'x11vnc -display ' + re.escape(a.display) + r' .*-localhost .*-rfbport ' + str(a.vnc_port) + r'\b', conf), a.platform
    assert 'websockify' not in conf and '6080' not in compose and '6081' not in compose
    assert dockerfile.split('EXPOSE', 1)[1].splitlines()[0].split() == ['8765']


def test_browser_starts_on_the_configured_display(monkeypatch):
    seen = {}

    class Context:
        pages = []
        def on(self, *_a):pass
        async def new_page(self):return object()

    async def launch(profile_dir, **kwargs):
        seen.update(kwargs);return Context()

    import cloakbrowser
    monkeypatch.setattr(cloakbrowser, 'launch_persistent_context_async', launch)
    monkeypatch.setenv('DISPLAY', ':99')
    session = BrowserSession(BrowserConfig(profile_dir='/tmp/p', display=':100'), PacingConfig())
    asyncio.run(session.start())
    assert seen['env']['DISPLAY'] == ':100'
    seen.clear()
    asyncio.run(BrowserSession(BrowserConfig(profile_dir='/tmp/p'), PacingConfig()).start())
    assert 'env' not in seen  # 没有指定屏幕的会话（通用网页、命令行）照旧用进程自己的 DISPLAY


@pytest.mark.parametrize('platform', ['boss', 'liepin'])
def test_platform_sessions_use_their_platform_display(tmp_path, platform):
    from types import SimpleNamespace
    from cloakup.workbench import WebSession
    mode = 'boss_autopilot' if platform == 'boss' else 'liepin_autopilot'
    session = WebSession(SimpleNamespace(root=tmp_path, db=Database(tmp_path)), {'mode': mode, 'params': {}})
    assert session.platform == platform and session.cfg.display == sp.adapter_for(platform).display


def test_todo_links_use_each_platforms_generated_view(monkeypatch):
    monkeypatch.setenv('CLOAKUP_PUBLIC_PORT', '8766')
    from cloakup import attention
    from cloakup.browser_view import browser_url
    assert browser_url(sp.adapter_for('boss'), control=True) in attention.browser_control()
    assert attention.browser_view_url('liepin', control=True) == browser_url(sp.adapter_for('liepin'), control=True)


def test_restored_session_brings_the_page_it_drives_to_the_front(monkeypatch):
    # 12-02 16:18／16:27 猎聘：浏览器重启恢复了上次的标签页（沟通页、一位候选人的详情页、两个空白页），前台是空白页，
    # 系统驱动的页面在后台。后台标签页不跑动画帧，Playwright 等不到元素“稳定”，找人页上的点击 15 秒超时，任务被暂停；
    # BOSS 15:42 重启后沟通页卡在“加载中”很可能是同一原因。启动选定要驱动的页面后把它切到前台。
    fronted = []

    class Page:
        def __init__(self, url):self.url = url
        async def bring_to_front(self):fronted.append(self.url)

    class Context:
        def __init__(self, pages):self.pages = pages
        def on(self, *_a):pass
        async def new_page(self):p = Page('about:blank');self.pages.append(p);return p

    pages = [Page('about:blank'), Page('https://h.liepin.com/im/showmsgnewpage'), Page('https://h.liepin.com/resume/showresumedetail/?res_id_encode=x')]
    async def launch(profile_dir, **kwargs):return Context(pages)
    import cloakbrowser
    monkeypatch.setattr(cloakbrowser, 'launch_persistent_context_async', launch)
    session = BrowserSession(BrowserConfig(profile_dir='/tmp/p', extra_args=['--restore-last-session']), PacingConfig())
    session.platform = 'liepin'
    asyncio.run(session.start())
    assert session.page is pages[1] and fronted == ['https://h.liepin.com/im/showmsgnewpage']
    fronted.clear()
    asyncio.run(BrowserSession(BrowserConfig(profile_dir='/tmp/p'), PacingConfig()).start())
    assert fronted == ['about:blank']  # 不恢复会话时同样把第一页切到前台


def test_page_without_bring_to_front_or_a_failing_one_does_not_break_start(monkeypatch):
    class Page:
        url = 'about:blank'
        async def bring_to_front(self):raise RuntimeError('target closed')

    class Context:
        pages = [Page()]
        def on(self, *_a):pass

    async def launch(profile_dir, **kwargs):return Context()
    import cloakbrowser
    monkeypatch.setattr(cloakbrowser, 'launch_persistent_context_async', launch)
    asyncio.run(BrowserSession(BrowserConfig(profile_dir='/tmp/p'), PacingConfig()).start())


def test_liepin_browser_reports_beijing_time_and_the_parser_agrees_12_02(tmp_path, monkeypatch):
    # 12-02 17:25 猎聘：执行浏览器没设时区，跟着容器用 UTC，页面把管理员 17:21 代点的招呼显示成“09:21”，认人模块按北京时间读成
    # 上午 9:21、早于 17:07 交出，列表初筛就排除了这一行，没打开核对。管理员决定改成北京时间；猎聘的浏览器对网站报告北京时间，
    # 认人模块读页面时间也按同一个时区（两处绑在一起，改一边忘另一边会在这里失败）。
    # BOSS 暂不改：历史来信的去重指纹含消息元素上的时间属性，它与时区是否相关尚未在页面上核实。
    from types import SimpleNamespace
    from cloakup import liepin_contact
    from cloakup.workbench import WebSession
    lp = WebSession(SimpleNamespace(root=tmp_path, db=Database(tmp_path)), {'mode': 'liepin_autopilot', 'params': {}})
    boss = WebSession(SimpleNamespace(root=tmp_path, db=Database(tmp_path)), {'mode': 'boss_autopilot', 'params': {}})
    assert lp.cfg.timezone == 'Asia/Shanghai' == str(liepin_contact.TZ) and boss.cfg.timezone is None
    seen = {}

    class Context:
        pages = []
        def on(self, *_a):pass
        async def new_page(self):return SimpleNamespace(url='about:blank')

    async def launch(profile_dir, **kwargs):seen.update(kwargs);return Context()
    import cloakbrowser
    monkeypatch.setattr(cloakbrowser, 'launch_persistent_context_async', launch)
    lp.cfg.extra_args = []
    asyncio.run(lp.start())
    assert seen['timezone'] == 'Asia/Shanghai'
    seen.clear();boss.cfg.extra_args = [];asyncio.run(boss.start())
    assert 'timezone' not in seen


# 12-03 Windows 本机迁移：Windows 上没有虚拟屏幕，两个平台的浏览器在同一块真实桌面上左右并排、各 1440x1000；Linux 行为不变。
def test_windows_has_no_display_and_side_by_side_windows():
    from cloakup.sourcing_platform import adapter_for, display_for, window_args
    boss, liepin = adapter_for('boss'), adapter_for('liepin')
    assert display_for(boss, 'win32') is None and display_for(boss, 'linux') == ':99'
    assert window_args(boss, 'win32') == ['--window-position=0,0', '--window-size=1440,1000']
    assert window_args(liepin, 'win32') == ['--window-position=1440,0', '--window-size=1440,1000']
    assert window_args(liepin, 'linux') == []


def test_container_limits_allocator_arenas_12_12():
    # 12-12 现场：glibc 默认每个线程可各占一块 64MB 内存区（上限 8×核数），工作台线程多、数据大，占到 1.7GB 不还，
    # Docker 虚拟机内存和交换区用满。容器里把内存区数量限制到 2。
    compose = (ROOT / 'compose.yaml').read_text()
    assert "MALLOC_ARENA_MAX: '2'" in compose
