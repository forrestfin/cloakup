# 11-29 猎聘第 2 批 Task 8：猎聘职位列表与主动沟通额度只读。页面替身把夹具装进 node 假 DOM（tests/liepin_dom.py），跳转按网址换夹具。
from types import SimpleNamespace as NS

import pytest

from cloakup import boss_jobs as bj, liepin_jobs as lj
from cloakup.access import PlatformRiskNotice
from cloakup.sourcing import SourcingError
from tests.liepin_dom import evaluate, fixture

PAGES = {lj.JOB_LIST_URL: 'jobs.html', lj.HOME_URL: 'home_notice.html', lj.CHAT_URL: 'chat_list.html'}


class Page:
    def __init__(self, url, html):
        self.url, self.html = url, html
        self._stealth_world = NS(evaluate=self._eval)
    def is_closed(self):return False
    async def _eval(self, expr):
        if expr == '1':return 1
        return evaluate(self.html, expr, self.url)


def session_for(pages=None, url=lj.CHAT_URL):
    pages = {**PAGES, **(pages or {})}
    page = Page(url, fixture(pages[url]))
    navs = []
    async def navigate(target):
        navs.append(target)
        name = pages[target]
        page.url = 'https://h.liepin.com/account/login' if name == 'login.html' else target
        page.html = fixture(name)
    s = NS(page=page, context=NS(pages=[page]), platform='liepin', navigate=navigate, pacer=None)
    s.navs = navs
    return s


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def sleep(_):pass
    monkeypatch.setattr(lj.asyncio, 'sleep', sleep)


async def test_read_published_from_fixture():
    s = session_for()
    outcome = await lj.read_published(s)
    assert [(j['encrypt_id'], j['title'], j['city'], j['status']) for j in outcome['jobs']] == [
        ('12345678', '测试职位A', '示例城市甲-示例区(示例部门一)', '正在发布'), ('87654321', '测试职位B', '示例城市乙-示例区(示例部门二)', '正在发布')]
    # 与 boss_jobs.read_published 同形：外层键相同，条目键是 BOSS 条目的键加 city。
    assert {'jobs', 'read_at', 'truncated', 'option_count', 'row_count', 'total_rows'} <= set(outcome) and outcome['truncated'] is False
    boss_keys = set(bj.merge([], [{'title': 'x', 'detail': None, 'status': 'open', 'status_text': ''}])[0])
    assert all(set(j) == boss_keys | {'city'} and j['recommendable'] for j in outcome['jobs'])
    assert s.navs == [lj.JOB_LIST_URL, lj.CHAT_URL]  # 只读职位列表页，读完回沟通页


async def test_quota_parse_from_fixture():
    # 控制方裁定：首页“我的权益”只有一个数字，暂定为剩余；used／total 页面上没有，记 None（第 3 批核实）。
    s = session_for()
    assert await lj.read_outreach_quota(s) == {'used': None, 'total': None, 'remaining': 46}
    assert s.navs == [lj.HOME_URL, lj.CHAT_URL]


async def test_quota_missing_returns_none():
    # 首页没有“主动沟通”一项（改版、没画出来）：返回 None，不报错，照样回沟通页。
    s = session_for({lj.HOME_URL: 'jobs.html'})
    assert await lj.read_outreach_quota(s) is None
    assert s.navs == [lj.HOME_URL, lj.CHAT_URL]


async def test_home_standing_notice_is_not_a_risk_stop():
    # 首页常驻合规公告里有“违规”：不是风险提示，不停（liepin_access 排除）。
    assert evaluate(fixture('home_notice.html'), lj.liepin_chat.RECOVERY_GUARD_JS)['risk_notice'] in (None, '', False)


async def test_login_page_is_page_level_and_stays():
    s = session_for({lj.JOB_LIST_URL: 'login.html', lj.HOME_URL: 'login.html'})
    with pytest.raises(SourcingError) as caught:await lj.read_published(s)
    assert caught.value.error_level == 'page' and caught.value.error_code == 'login_required'
    assert s.navs == [lj.JOB_LIST_URL]  # 掉登录：不再跳回沟通页
    s = session_for({lj.HOME_URL: 'login.html'})
    with pytest.raises(SourcingError):await lj.read_outreach_quota(s)
    assert s.navs == [lj.HOME_URL]


async def test_risk_dialog_stops_without_navigating_back():
    s = session_for({lj.JOB_LIST_URL: 'risk_dialog.html'})
    with pytest.raises(PlatformRiskNotice):await lj.read_published(s)
    assert s.navs == [lj.JOB_LIST_URL]


def test_parse_rows_drops_bad_ids_and_duplicates():
    rows = [{'id': '12345678', 'title': '甲', 'place': ''}, {'id': '12345678', 'title': '甲', 'place': ''}, {'id': 'abc', 'title': '乙'}, {'id': '23456789', 'title': ''}]
    assert [(j['encrypt_id'], j['city'], j['detail']) for j in lj.parse_rows(rows)] == [('12345678', '', None)]


async def test_chat_blocker_sees_draft_and_passes_clean_chat():
    s = session_for()
    assert await lj.chat_blocker(s) is None
    s.page.url = 'https://h.liepin.com/'
    assert await lj.chat_blocker(s) is None  # 不在沟通页：没有可丢的草稿，放行
    s = session_for()
    s.page.html = DRAFT_HTML
    assert await lj.chat_blocker(s) == 'draft'  # 输入框里有未发送的文字：不离开沟通页
    s.page.html = fixture('chat_read.html')
    assert await lj.chat_blocker(s) is None  # 打开了会话、输入框为空：放行


DRAFT_HTML = fixture('chat_read.html').replace('im-ui-textarea"></textarea>', 'im-ui-textarea">管理员没发出去的文字</textarea>')
assert DRAFT_HTML != fixture('chat_read.html')


async def test_quota_read_once_per_day(tmp_path, monkeypatch, liepin_adapter):
    # 控制方裁定：执行器每个平台每天最多读一次额度（当天第一轮、整页跳转余量 ≥ 3：去首页一次、回沟通页一次），记在 platform_quota/liepin；读不到也算读过，当天不再重读。
    import dataclasses
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from cloakup import autopilot as ap, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db = Database(tmp_path);account = AccountExecution(db)
    reads = []
    async def read_outreach_quota(session):reads.append(1);return {'used': None, 'total': None, 'remaining': 46}
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, jobs=NS(read_outreach_quota=read_outreach_quota)))
    manager = NS(db=db, account_execution=account)
    session = NS(platform='liepin')
    day1 = datetime(2026, 11, 30, 10, 0, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp();day2 = day1 + 86400
    room = {'ok': False, 'calls': []}
    monkeypatch.setattr(account, 'navigation_room', lambda need, now=None, **kw: room['calls'].append((need, kw)) or room['ok'])
    assert await ap.read_platform_quota(manager, session, now=day1) is None and reads == []  # 整页跳转不够：不读，也不记
    assert room['calls'] == [(3, {'env': 'liepin:default'})]
    with pytest.raises(FileNotFoundError):db.get('platform_quota', 'liepin')
    room['ok'] = True
    doc = await ap.read_platform_quota(manager, session, now=day1)
    assert reads == [1] and doc == db.get('platform_quota', 'liepin')
    assert {k: doc[k] for k in ('day', 'used', 'total', 'remaining')} == {'day': '2026-11-30', 'used': None, 'total': None, 'remaining': 46} and doc['read_at']
    assert await ap.read_platform_quota(manager, session, now=day1 + 3600) is None and reads == [1]  # 当天不再重读
    await ap.read_platform_quota(manager, session, now=day2)
    assert reads == [1, 1] and db.get('platform_quota', 'liepin')['day'] == '2026-12-01'
    # BOSS 没有额度读取：什么都不做。
    assert await ap.read_platform_quota(manager, NS(platform='boss'), now=day2) is None and reads == [1, 1]


async def test_quota_not_found_still_counts_as_read(tmp_path, monkeypatch, liepin_adapter):
    import dataclasses
    from cloakup import autopilot as ap, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db = Database(tmp_path);account = AccountExecution(db);reads = []
    async def read_outreach_quota(session):reads.append(1);return None
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, jobs=NS(read_outreach_quota=read_outreach_quota)))
    manager = NS(db=db, account_execution=account)
    doc = await ap.read_platform_quota(manager, NS(platform='liepin'))
    assert doc['remaining'] is None and doc['used'] is None and doc['total'] is None and reads == [1]
    assert await ap.read_platform_quota(manager, NS(platform='liepin')) is None and reads == [1]


async def test_readonly_executor_runs_read_errands_and_reads_quota(tmp_path, monkeypatch, liepin_readonly):
    # 只读平台的执行器：每轮安全点做读取类代办（read_errands_at_safe_point），并在当天第一轮读一次额度。
    # 12-01 第 3a 批 Task 7：真猎聘适配已可写，这里用 liepin_readonly 替身钉回只读。
    import dataclasses
    from cloakup import autopilot as ap, browser_errands, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db = Database(tmp_path);a = AccountExecution(db)
    a.set_task('lp-task', ['l1'], 'running', env='liepin:default')
    case = {'id': 'l1', 'autonomy': {'enabled': True, 'poll_seconds': 120}, 'execution': {}, 'candidates': {}}
    calls = []
    async def checkpoint(job):pass
    async def sync(manager, job, session, c):calls.append('sync');return 1
    async def errands(manager, job, session):calls.append('read_errands')
    async def boss_errands(manager, job, session):calls.append('errands')
    async def quota(manager, session, now=None):calls.append('quota')
    class EndPass(Exception):pass
    async def sleep(seconds):raise EndPass
    async def noop(*args):pass
    monkeypatch.setattr(ap, 'sync_and_follow', sync);monkeypatch.setattr(ap.asyncio, 'sleep', sleep)
    monkeypatch.setattr(browser_errands, 'read_errands_at_safe_point', errands);monkeypatch.setattr(browser_errands, 'at_safe_point', boss_errands)
    async def rehearsal(manager, job, session):calls.append('rehearsal')  # 11-30 Task 6：读取类代办之后再做一条演练代办
    monkeypatch.setattr(browser_errands, 'rehearsal_at_safe_point', rehearsal)
    monkeypatch.setattr(ap, 'read_platform_quota', quota)
    monkeypatch.setattr(ap, 'apply_safe_point_changes', lambda manager, job, platform, **kw: calls.append('safe_point:' + platform))  # 终审 Critical 1：按本平台过滤
    monkeypatch.setattr(ap, 'heal_paused_tasks', noop);monkeypatch.setattr(ap, 'recheck_page_problem_pauses', noop);monkeypatch.setattr(ap, 'withdrawn_case', lambda *a: False)
    import cloakup.greeting_policy as gp
    monkeypatch.setattr(gp, 'key', lambda *a: 'k')
    chat = NS(begin_list_round=lambda *a: None, end_list_round=lambda *a: None)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_readonly, chat=chat))
    manager = NS(account_execution=a, db=db, cases=NS(load=lambda cid: case, list=lambda: [case]), definitions=NS(get=lambda tid: {'config': {'target_resumes': 2}}),
                 checkpoint=checkpoint, persist=lambda job: None, event=lambda *args: None, jobs={})
    with pytest.raises(EndPass):await ap.run_account_executor(manager, {'id': 'lp-run', 'params': {}}, NS(platform='liepin'))
    assert [c for c in calls if not c.startswith('safe_point')][:4] == ['read_errands', 'rehearsal', 'quota', 'sync'] and 'errands' not in calls
    assert 'safe_point:liepin' in calls and 'safe_point:boss' not in calls


async def test_quota_read_waits_while_the_chat_page_has_a_draft(tmp_path, monkeypatch, liepin_adapter):
    # 复审 Important #2：读额度要离开沟通页，先查草稿；有草稿（或读不出来）就不读、不记当天，下一轮再试。
    import dataclasses
    from cloakup import autopilot as ap, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db = Database(tmp_path);account = AccountExecution(db);reads = [];state = {'blocked': 'draft'}
    async def read_outreach_quota(session):reads.append(1);return {'used': None, 'total': None, 'remaining': 46}
    async def chat_blocker(session):return state['blocked']
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, jobs=NS(read_outreach_quota=read_outreach_quota, chat_blocker=chat_blocker)))
    manager = NS(db=db, account_execution=account);session = NS(platform='liepin')
    for blocked in ('draft', 'unreadable'):
        state['blocked'] = blocked
        assert await ap.read_platform_quota(manager, session) is None and reads == []
        with pytest.raises(FileNotFoundError):db.get('platform_quota', 'liepin')
    state['blocked'] = None
    assert (await ap.read_platform_quota(manager, session))['remaining'] == 46 and reads == [1]


async def test_quota_read_with_real_blocker_keeps_the_draft(tmp_path, monkeypatch, liepin_adapter):
    # 用真实的 liepin_jobs（夹具会话）：沟通页输入框有草稿时不跳转去首页。
    import dataclasses
    from cloakup import autopilot as ap, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, jobs=lj))
    db = Database(tmp_path);manager = NS(db=db, account_execution=AccountExecution(db))
    s = session_for();s.page.html = DRAFT_HTML
    assert await ap.read_platform_quota(manager, s) is None and s.navs == []
    s = session_for()
    assert (await ap.read_platform_quota(manager, s))['remaining'] == 46 and s.navs == [lj.HOME_URL, lj.CHAT_URL]


# ---- 11-29 审阅修复 A3（BOSS 11-28 被警告后）：原来只在刚打开页面时查一次登录、验证、风险提示和弹窗，读完直接跳回沟通页；
# 读的过程中才画出来的弹窗被跳转冲掉、没人看到。现在每次跳转离开当前页面之前都再查一次，查到就停在原页面、不跳转。
LATE_UNKNOWN = '<div role="dialog" aria-modal="true"><div class="ant-modal-title">温馨提示</div><div>您有一条新的服务通知</div></div></body>'
LATE_RISK = '<div role="dialog" aria-modal="true"><div class="ant-modal-title">提示</div><div>检测到账号存在安全风险</div></div></body>'


def _late(s, trigger, modal):
    """读到 trigger 这段脚本之后，页面上才出现弹窗。"""
    plain = s.page._eval
    async def late(expr):
        value = await plain(expr)
        if expr == trigger:s.page.html = s.page.html.replace('</body>', modal)
        return value
    s.page._stealth_world = NS(evaluate=late)


@pytest.mark.parametrize('modal,error,code', [(LATE_UNKNOWN, SourcingError, 'unknown_dialog'), (LATE_RISK, PlatformRiskNotice, None)])
async def test_dialog_rendered_after_the_first_check_is_seen_before_navigating_back(modal, error, code):
    for read, trigger, url in ((lj.read_published, lj.ROWS_JS, lj.JOB_LIST_URL), (lj.read_outreach_quota, lj.QUOTA_JS, lj.HOME_URL)):
        s = session_for();stops = []
        s.manager, s.job = NS(platform_risk_stop=lambda job, notice, stops=stops, **kw: stops.append(notice)), {'id': 'run'}
        _late(s, trigger, modal)
        with pytest.raises(error) as caught:await read(s)
        assert s.navs == [url]  # 停在原页面：不跳回沟通页把弹窗冲掉
        if code:assert (caught.value.error_level, caught.value.error_code) == ('page', code) and stops == []
        else:assert stops == ['安全风险']


async def test_dialog_on_the_current_page_stops_before_the_first_navigation():
    # 调用方离开沟通页前的检查之后才出现的弹窗：打开职位列表、首页之前再查一次，查到就不跳转。
    for read in (lj.read_published, lj.read_outreach_quota):
        s = session_for()
        s.page.html = fixture('unknown_dialog.html')
        with pytest.raises(SourcingError) as caught:await read(s)
        assert caught.value.error_code == 'unknown_dialog' and s.navs == []
        s = session_for();stops = []
        s.manager, s.job = NS(platform_risk_stop=lambda job, notice, stops=stops, **kw: stops.append(notice)), {'id': 'run'}
        s.page.html = fixture('chat_list.html').replace('</body>', LATE_RISK)
        with pytest.raises(PlatformRiskNotice):await read(s)
        assert s.navs == [] and stops == ['安全风险']


async def test_unreadable_page_state_is_not_navigated_away_from():
    # 离开前读不出页面状态（读取超时）：不跳转，留在原页面，只记日志；读到的职位照常返回。
    s = session_for()
    plain = s.page._eval;seen = []
    async def flaky(expr):
        if expr == lj.liepin_chat.RECOVERY_GUARD_JS:
            seen.append(s.page.url)
            if len(seen) == 3:raise TimeoutError('read')
        return await plain(expr)
    s.page._stealth_world = NS(evaluate=flaky)
    outcome = await lj.read_published(s)
    assert len(outcome['jobs']) == 2 and s.navs == [lj.JOB_LIST_URL] and seen == [lj.CHAT_URL, lj.JOB_LIST_URL, lj.JOB_LIST_URL]


# ---- 11-30 猎聘外联演练 Task 3：绑定时读职位详情（JD）。夹具 job_detail.html 的结构来自 11-30 骨架采集（/job/gethjobdetail），文字虚构。
# 12-01 现场：用 jobid= 打开详情页弹出“参数非法！”；职位列表页职位名链接的参数是 hjobId=（与 data-row-key 同一个数字）。
DETAIL = 'https://h.liepin.com/job/gethjobdetail?hjobId=12345678&tab1=Details'


async def test_read_job_detail_returns_a_snapshot_bind_job_accepts(tmp_path):
    from cloakup.sourcing import CaseStore
    from cloakup.storage import Database
    assert lj.detail_url('12345678') == DETAIL
    s = session_for({DETAIL: 'job_detail.html'})
    snapshot = await lj.read_job_detail(s, '12345678')
    assert set(snapshot) == {'title', 'company', 'location', 'requirements'}
    assert (snapshot['title'], snapshot['company'], snapshot['location']) == ('测试职位A', '示例企业甲', '示例城市甲')
    lines = snapshot['requirements'].split('\n')
    # 职位要求各项用页面自己的标签逐行写，后接职位描述正文；薪资、负责人等不进 requirements。
    assert lines[:5] == ['工作年限：5-10年', '学历要求：本科', '是否统招全日制：不限', '语言要求：不限', '行业要求：示例行业']
    assert '岗位职责：' in lines and '2、沟通表达清楚。' in lines and '' not in lines
    assert not any(w in snapshot['requirements'] for w in ('面议', '示例人', '示例类别'))
    assert s.navs == [DETAIL, lj.CHAT_URL]  # 共 2 次整页跳转：去详情页、回沟通页（同一标签页，不靠点开新标签）
    db = Database(tmp_path);cases = CaseStore(tmp_path, db);case = cases.create(lj.JOB_LIST_URL, '测试职位A')
    cases.bind_job(case, snapshot)
    assert cases.load(case['id'])['job']['snapshot'] == snapshot


async def test_read_job_detail_without_requirements_returns_empty_and_goes_back():
    # 详情页没画出职位要求和描述（改版、没加载完）：requirements 为空，不报页面级问题，照样回沟通页。
    import re
    html = re.sub(r'<ul class="basic-requirements">.*?</ul>', '', fixture('job_detail.html'))
    html = re.sub(r'<div class="job-description">.*?</div>', '', html)
    s = session_for({DETAIL: 'job_detail.html'})
    async def navigate(target, nav=s.navigate):
        await nav(target)
        if target == DETAIL:s.page.html = html
    s.navigate = navigate
    snapshot = await lj.read_job_detail(s, '12345678')
    assert snapshot['requirements'] == '' and snapshot['title'] == '测试职位A' and s.navs == [DETAIL, lj.CHAT_URL]


async def test_read_job_detail_login_lost_stays_and_raises():
    s = session_for({DETAIL: 'login.html'})
    with pytest.raises(SourcingError) as caught:await lj.read_job_detail(s, '12345678')
    assert caught.value.error_code == 'login_required' and s.navs == [DETAIL]


def test_job_detail_selectors_hit_the_fixture():
    from cloakup import liepin_selectors as ls
    from tests.liepin_dom import count
    html = fixture('job_detail.html')
    names = [n for n in ls.REGISTRY if n.startswith('job_detail.')]
    assert names and all(ls.REGISTRY[n]['page'] == 'job_detail' and ls.REGISTRY[n]['use'] == 'read' for n in names)
    assert all(count(html, ls.selector(n)) >= 1 for n in names)
    assert count(html, ls.selector('job_detail.requirement')) == 5



@pytest.mark.parametrize('failure', ['budget', 'unreadable'])
async def test_read_job_detail_not_back_on_chat_is_not_a_success(failure):
    # fix round 1 Important 1：读完回不到沟通页（整页跳转预算用完、离开前读不出页面状态）不算读完：预算用完原样报出（调用方放回排队），其他按单条问题报出。
    from cloakup.account_execution import ActionBudgetExhausted
    s = session_for({DETAIL: 'job_detail.html'})
    if failure == 'budget':
        nav = s.navigate
        async def navigate(target):
            if target == lj.CHAT_URL:raise ActionBudgetExhausted('navigate', None)
            await nav(target)
        s.navigate = navigate
        with pytest.raises(ActionBudgetExhausted):await lj.read_job_detail(s, '12345678')
    else:
        plain = s.page._eval;seen = []
        async def flaky(expr):
            if expr == lj.liepin_chat.RECOVERY_GUARD_JS and s.page.url == DETAIL:
                seen.append(1)
                if len(seen) == 2:raise TimeoutError('read')
            return await plain(expr)
        s.page._stealth_world = NS(evaluate=flaky)
        with pytest.raises(SourcingError) as caught:await lj.read_job_detail(s, '12345678')
        assert (caught.value.error_level, caught.value.error_code) == ('item', 'read_timeout')
    assert s.navs == [DETAIL] and s.page.url == DETAIL


async def test_page_changing_during_the_leave_check_is_unreadable_not_a_page_stop():
    # 12-01 13:31 现场：午休后第一批演练模型网关连不上提前收尾，回沟通页前的离开检查读页面时页面已变化（读前读后不在同一页），
    # 按页面级问题暂停了整个任务。离开检查只是“跳转前再看一眼”：页面中途变了按读不出处理（不跳转、只记日志），由执行器下一轮自己再查。
    s = session_for()
    s.page.is_closed = lambda: True
    assert await lj._leave_check(s) is False
    s = session_for()
    async def moved(expr):
        s.page.url = 'https://h.liepin.com/job/showlistpage';return {}
    s.page._stealth_world = NS(evaluate=moved)
    assert await lj._leave_check(s) is False


async def test_placeholder_zero_is_waited_out_12_22(monkeypatch):
    # 12-22 现场（issue #64）：首页刚打开时“主动沟通”先显示 0，读早了记成 0，整天不首聊；管理员看到的是 50。0 要多等几次再信。
    seen = []
    async def read(session, path, expression):
        if expression != lj.QUOTA_JS: return await inner(session, path, expression)
        seen.append(1); return [{'name': '主动沟通', 'value': '0' if len(seen) < 3 else '50'}]
    inner = lj._read; monkeypatch.setattr(lj, '_read', read)
    assert (await lj.read_outreach_quota(session_for()))['remaining'] == 50 and len(seen) == 3
    async def zero(session, path, expression): return [{'name': '主动沟通', 'value': '0'}] if expression == lj.QUOTA_JS else await inner(session, path, expression)
    monkeypatch.setattr(lj, '_read', zero)
    assert (await lj.read_outreach_quota(session_for()))['remaining'] == 0  # 一直是 0：照实返回，由执行器隔一阵复核


async def test_zero_quota_is_confirmed_by_a_second_read_and_never_locks_the_day_12_22(tmp_path, monkeypatch, liepin_adapter, no_jitter):
    import dataclasses
    from cloakup import autopilot as ap, job_quota as jq, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db = Database(tmp_path); values = [0, 50]; now = 1_800_000_000.0
    async def read_outreach_quota(session): return {'used': None, 'total': None, 'remaining': values.pop(0)}
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, jobs=NS(read_outreach_quota=read_outreach_quota)))
    account = AccountExecution(db); monkeypatch.setattr(account, 'navigation_room', lambda *a, **k: True)
    manager = NS(db=db, account_execution=account); session = NS(platform='liepin'); day = ap.day_key(now)
    read = lambda at: ap.read_platform_quota(manager, session, now=at)
    assert (await read(now))['zero_reads'] == 1 and jq._platform_quota(db, 'liepin', day) is None  # 第一次读到 0：还不作数，按级别算
    assert await read(now + 60) is None and len(values) == 1
    assert (await read(now + ap.QUOTA_ZERO_RECHECK[0]))['remaining'] == 50 and jq._platform_quota(db, 'liepin', day)['remaining'] == 50
    assert await read(now + 4 * 3600) is None  # 读到了就不再读
    # 两次都是 0 才算用完；之后仍隔一阵再看，当天次数有上限。
    db.delete('platform_quota', 'liepin'); values[:] = [0] * 20; at = now; reads = 0
    for _ in range(60):
        reads += await read(at) is not None; at += 300
        if reads == 2: assert jq._platform_quota(db, 'liepin', day)['remaining'] == 0
    assert reads <= len(ap.QUOTA_ZERO_RECHECK) + 1
    # 更新前留下的当天 0（没有 zero_reads）：同样重读。
    db.put('platform_quota', 'liepin', {'id': 'liepin', 'day': day, 'remaining': 0, 'read_at': now, 'attempted_at': now}); values[:] = [50]
    assert jq._platform_quota(db, 'liepin', day) is None and (await read(now + 3600))['remaining'] == 50
