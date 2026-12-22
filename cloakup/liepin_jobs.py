"""猎聘职位列表与主动沟通额度只读（11-29 猎聘第 2 批 Task 8）。返回形状与 boss_jobs 同名函数一致，浏览器代办和执行器不分平台。

只读：职位列表页 https://h.liepin.com/job/showlistpage 只读表格行（默认显示正在发布的职位），不点“查看／操作／刷新”；
额度直接从首页 https://h.liepin.com/ 的“我的权益”数据块读“主动沟通”一项的数字，不额外打开“我的特权”页、不点任何按钮。
每次读取：离开沟通页前由调用方核对草稿（browser_errands），跳转后先查登录、验证、风险提示和看不懂的弹窗（猎聘检查脚本，排除首页常驻公告），
读完回沟通页；登录失效、平台验证、风险提示、弹窗按页面级问题报出，不再跳转。读到的职位只存本机，不发给模型。
11-30 猎聘外联演练 Task 3：绑定职位时读职位详情（JD，read_job_detail）：在当前标签页直接打开详情地址（不点列表里的链接、不靠新标签页），
只读页面头部的职位名、企业名，“职位基本信息”里的工作地点，“职位要求”各项和“职位描述”正文；刷新、编辑、更多操作永不点击。读完回沟通页，共 2 次整页跳转。
读到的是岗位自己的文字（不是候选人资料），只写进本机岗位档案，本任务不发给模型。
11-29 审阅修复 A3：每次跳转离开当前页面之前（去职位列表、去首页、回沟通页）都再查一次登录、验证、风险提示和弹窗（_leave_check）：
读的过程中才画出来的弹窗在跳转前被看到，不被跳转冲掉；查到就停在原页面，状态读不出来也不跳转。
"""
from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import urlparse

from . import liepin_access, liepin_chat
from .liepin_selectors import inject
from .logbook import log
from .pacing import jitter
from .sourcing import SourcingError

CHAT_URL = liepin_chat.CHAT_URL
HOME_URL = 'https://h.liepin.com/'
JOB_LIST_URL = 'https://h.liepin.com/job/showlistpage'
HOST = 'h.liepin.com'
# 职位详情：11-30 骨架采集到的路径是 /job/gethjobdetail（列表里的链接也指向它）；摸底笔记写的 /job/getjobdetail 也认（跳转后落在哪个都读）。
DETAIL_PATH = '/job/gethjobdetail'
DETAIL_PATHS = (DETAIL_PATH, '/job/getjobdetail')
DESCRIPTION_LIMIT = 4000
# 职位标识：表格行 data-row-key（采样为 8 位数字）。
JOB_ID = re.compile(r'\d{4,12}')
MAX_ROWS = 50
# 列表页默认只列正在发布的职位（底部按钮“批量刷新正在发布职位”），读到的行都按正在发布记。
PUBLISHED = '正在发布'
OUTREACH_LABEL = '主动沟通'
# 刚跳转后表格、权益块要一会儿才画出来：有上限地等几次（只读 DOM，不刷新、不点击）。
WAIT_READS = 8

ROWS_JS = inject(r'''(max=>{const t=e=>((e&&e.innerText)||'').replace(/\s+/g,' ').trim();
 const rows=Array.from(document.querySelectorAll('@@jobs.row@@'));
 return {total:rows.length,rows:rows.slice(0,max).map(e=>({id:e.getAttribute('data-row-key')||'',title:t(e.querySelector('@@jobs.title@@')),place:t(e.querySelector('@@jobs.place@@'))}))}})(''' + str(MAX_ROWS) + ')')
# 职位详情：各项 li 的标签和值（页面上先后顺序没在骨架里见到文字，按子节点顺序拼，缺冒号时补“：”）；职位描述按换行分行。
DETAIL_JS = inject(r'''(()=>{const c=s=>(s||'').replace(/[ \t\u00a0\u3000]+/g,' ').trim();const t=e=>c(e&&e.innerText);
 const line=li=>{let out='';for(const n of li.childNodes){const p=c(n.nodeType===3?n.nodeValue:n.innerText);if(!p)continue;out+=(out&&!/[:：]$/.test(out)?'：':'')+p}return out};
 const all=s=>Array.from(document.querySelectorAll(s));const d=document.querySelector('@@job_detail.description@@');
 return {ready:!!document.querySelector('@@job_detail.root@@'),title:t(document.querySelector('@@job_detail.title@@')),company:t(document.querySelector('@@job_detail.company@@')),
  items:all('@@job_detail.item@@').map(line),requirements:all('@@job_detail.requirement@@').map(line),description:d?(d.innerText||''):''}})()''')
# “我的权益”各项：第一个 p 是数字，第二个 p 是名称。
QUOTA_JS = inject(r'''(()=>{const t=e=>((e&&e.innerText)||'').replace(/\s+/g,'').trim();
 return Array.from(document.querySelectorAll('@@privileges.outreach@@')).map(e=>{const p=e.querySelectorAll('p');return {value:t(p[0]),name:t(p[1])}})})()''')


def _on(page, path):
    """path 可以是一个路径，也可以是几个都认的路径（tuple）。"""
    paths = path if isinstance(path, tuple) else (path,)
    try:
        parsed = urlparse(page.url)
        return not getattr(page, 'is_closed', lambda: False)() and parsed.hostname == HOST and (parsed.path.rstrip('/') or '/') in paths
    except (AttributeError, RuntimeError, TypeError):return False


async def _read(session, path, expression):
    """在指定的猎聘页面上只读求值；页面中途变了就不读。"""
    from .dom_reader import read_dom
    page = session.page
    def check():
        if not _on(page, path):raise SourcingError('猎聘页面已变化，未读取', error_level='page', error_code='page_changed')
    return await read_dom(page, expression, validate=check)


async def _leave_check(session):
    """跳转离开当前猎聘页面之前再查一次登录、验证、风险提示和看不懂的弹窗（只读，11-29 审阅修复 A3）。查到按页面级问题（或风险即停）报出，调用方不再跳转。
    返回 True 可以跳转；页面状态读不出来返回 False（不跳转，只记日志）。当前不在猎聘页面（空白页等）没有可查的，返回 True。"""
    url = getattr(session.page, 'url', '') or ''
    if liepin_chat._login_url(url):raise liepin_chat._login_error()
    parsed = urlparse(url)
    if not liepin_access.is_url(url) or parsed.hostname != HOST:return True
    try:state = await _read(session, parsed.path.rstrip('/') or '/', liepin_chat.RECOVERY_GUARD_JS)
    except (RuntimeError, TimeoutError) as exc:
        log('error', type='liepin_jobs', step='leave_check_unreadable', error_type=type(exc).__name__);return False
    except SourcingError as exc:
        # 12-01 13:31 现场：读的时候页面变了（或标签页已关）不等于页面出了问题：不跳转、只记日志，执行器下一轮自己再查页面。
        if exc.error_code != 'page_changed':raise
        log('error', type='liepin_jobs', step='leave_check_unreadable', error_type='page_changed', closed=bool(getattr(session.page, 'is_closed', lambda: False)()))
        return False
    liepin_chat._check_state(session, state)
    return True


async def _open(session, url, path, expression, ready):
    """离开沟通页、打开 url（计整页跳转预算），查登录、验证、风险提示和弹窗，等页面画好后读 expression。跳转前先在当前页面再查一次（_leave_check）。"""
    if not await _leave_check(session):raise SourcingError('离开当前页面前读不出页面状态，未跳转、未读取', error_level='item', error_code='read_timeout')
    liepin_chat.list_changed(session, 'navigate')
    await session.navigate(url)
    if liepin_chat._login_url(getattr(session.page, 'url', '')):raise liepin_chat._login_error()
    if not _on(session.page, path):raise SourcingError('猎聘页面没有打开到预期位置，未读取', error_level='page', error_code='page_changed')
    liepin_chat._check_state(session, await _read(session, path, liepin_chat.RECOVERY_GUARD_JS))
    value = await _read(session, path, expression)
    for _ in range(WAIT_READS):
        if ready(value):break
        await asyncio.sleep(jitter(1.0, .3))
        value = await _read(session, path, expression)
    return value


def _page_level(exc):
    from .access import PlatformRiskNotice
    return isinstance(exc, PlatformRiskNotice) or (isinstance(exc, SourcingError) and exc.error_level == 'page')


async def _back(session):
    """回沟通页；失败只记日志，执行器下一轮读列表时会自己打开沟通页。跳转前先在当前页面再查一次（_leave_check）：
    查到登录、验证、风险提示或弹窗就报出、停在原页面；状态读不出来也不跳转。
    返回 None 表示回到了沟通页；没回去时返回原因（'unreadable' 或跳转时的异常），需要的调用方据此不把读取算作完成（fix round 1）。"""
    if not await _leave_check(session):return 'unreadable'
    liepin_chat.list_changed(session, 'navigate')
    try:await session.navigate(CHAT_URL)
    except Exception as exc:
        log('error', type='liepin_jobs', step='return_failed', error_type=type(exc).__name__);return exc
    return None


def parse_rows(raw):
    """表格行 → 与 boss_jobs.merge 相同键的岗位条目（另带 city：第三列地点／部门说明，可能为空）；标识不合规、无职位名、重复的行丢弃。"""
    jobs = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):continue
        eid, title, place = str(item.get('id') or ''), str(item.get('title') or '').strip()[:80], str(item.get('place') or '').strip()[:60]
        if not JOB_ID.fullmatch(eid) or not title or any(j['encrypt_id'] == eid for j in jobs):continue
        jobs.append({'encrypt_id': eid, 'title': title, 'city': place, 'detail': place or None, 'status': PUBLISHED, 'status_text': PUBLISHED,
                     'recommendable': True, 'option_text': None})
    return jobs


async def read_published(session):
    """读职位列表页当前页（最多 MAX_ROWS 行，不翻页，超出时注明）；结束回沟通页（页面级问题时不再跳转）。"""
    started = time.time();page_level = False
    try:
        raw = await _open(session, JOB_LIST_URL, '/job/showlistpage', ROWS_JS, lambda v: isinstance(v, dict) and v.get('total'))
    except Exception as exc:
        page_level = _page_level(exc)
        if isinstance(exc, (RuntimeError, TimeoutError)) and not page_level:raise SourcingError('猎聘职位列表读取未完成（' + (str(exc)[:60] or type(exc).__name__) + '）') from exc
        raise
    finally:
        if not page_level:await _back(session)
    if not isinstance(raw, dict):raise SourcingError('猎聘职位列表读取未完成')
    total = raw.get('total') if type(raw.get('total')) is int else 0
    jobs = parse_rows((raw.get('rows') or [])[:MAX_ROWS])
    log('action', type='liepin_jobs_read', row_count=len(jobs), total_rows=total, truncated=total > MAX_ROWS, duration_ms=round((time.time() - started) * 1000))
    return {'jobs': jobs, 'read_at': time.time(), 'truncated': total > MAX_ROWS, 'option_count': len(jobs), 'row_count': len(jobs), 'total_rows': total}


def detail_url(encrypt_id):
    return 'https://' + HOST + DETAIL_PATH + '?hjobId=' + str(encrypt_id) + '&tab1=Details'


def _label_value(text):
    for sep in ('：', ':'):
        if sep in text:
            label, value = text.split(sep, 1);return label.strip(), value.strip()
    return text.strip(), ''


def parse_detail(raw):
    """详情页读到的文字 → 能直接交给 CaseStore.bind_job 的岗位快照：{'title','company','location','requirements'}。
    requirements：“职位要求”各项按页面标签逐行（“工作年限：5-10年”…），后接“职位描述”正文的非空行；两样都没读到时为空串（调用方据此判断没读到 JD）。"""
    raw = raw if isinstance(raw, dict) else {}
    lines = lambda v: [str(x).strip()[:120] for x in (v if isinstance(v, list) else []) if str(x or '').strip()]
    location = next((value for label, value in map(_label_value, lines(raw.get('items'))) if label == '工作地点' and value), '')
    body = [re.sub(r'[ \t\u00a0\u3000]+', ' ', x).strip() for x in str(raw.get('description') or '')[:DESCRIPTION_LIMIT].splitlines()]
    return {'title': str(raw.get('title') or '').strip()[:80], 'company': str(raw.get('company') or '').strip()[:80], 'location': location[:60],
            'requirements': '\n'.join(lines(raw.get('requirements')) + [x for x in body if x])}


async def read_job_detail(session, encrypt_id):
    """读一个职位的详情页（JD），返回岗位快照（见 parse_detail）；结束回沟通页（页面级问题时不再跳转）。共 2 次整页跳转：去详情页、回沟通页。
    详情页没画出职位要求和描述时返回 requirements 为空串，不报错；登录、验证、风险提示、弹窗按页面级问题报出。
    读完没能回到沟通页（整页跳转预算用完、离开前读不出页面状态、跳转出错）不算读完：预算用完原样报出（调用方放回排队），其他按单条问题报出（fix round 1）。"""
    if not JOB_ID.fullmatch(str(encrypt_id or '')):raise SourcingError('职位标识格式不符，未读取职位详情')
    started = time.time();page_level = False;stuck = None
    try:
        raw = await _open(session, detail_url(encrypt_id), DETAIL_PATHS, DETAIL_JS,
                          lambda v: isinstance(v, dict) and v.get('ready') and v.get('title') and (v.get('requirements') or str(v.get('description') or '').strip()))
    except Exception as exc:
        page_level = _page_level(exc)
        if isinstance(exc, (RuntimeError, TimeoutError)) and not page_level:raise SourcingError('猎聘职位详情读取未完成（' + (str(exc)[:60] or type(exc).__name__) + '）') from exc
        raise
    finally:
        if not page_level:stuck = await _back(session)
    if stuck is not None:
        from .account_execution import ActionBudgetExhausted
        if isinstance(stuck, ActionBudgetExhausted):raise stuck
        raise SourcingError('读完职位详情没能回到沟通页，本次读取不算完成；执行器下一轮会自己打开沟通页', error_level='item', error_code='read_timeout')
    snapshot = parse_detail(raw)
    log('action', type='liepin_job_detail_read', found=bool(snapshot['requirements']), line_count=len(snapshot['requirements'].splitlines()), has_location=bool(snapshot['location']),
        duration_ms=round((time.time() - started) * 1000))
    return snapshot


def parse_quota(items):
    """“主动沟通”一项的数字。暂定为今日剩余次数（采样只见到一个数字，是剩余还是已用待第 3 批对照“我的特权”页核实）；used／total 页面上没有，记 None。"""
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get('name') == OUTREACH_LABEL and re.fullmatch(r'\d{1,5}', str(item.get('value') or '')):
            return {'used': None, 'total': None, 'remaining': int(item['value'])}
    return None


async def read_outreach_quota(session):
    """读首页“我的权益”里的主动沟通次数；读不到返回 None，不报错。页面级问题（登录、验证、风险提示、弹窗）照常报出。结束回沟通页。"""
    page_level = False;items = None
    try:
        # 12-22 现场（issue #64）：权益块先画出 0、过一会儿才换成真实次数；0 要有上限地多等几次，一直是 0 才照实返回。
        items = await _open(session, HOME_URL, '/', QUOTA_JS, lambda v: (parse_quota(v) or {}).get('remaining', 0) > 0)
    except Exception as exc:
        page_level = _page_level(exc)
        if page_level:raise
        log('error', type='liepin_quota', step='read_failed', error_type=type(exc).__name__)
    finally:
        if not page_level:await _back(session)
    quota = parse_quota(items)
    log('action', type='liepin_quota_read', found=quota is not None, remaining=(quota or {}).get('remaining'))
    return quota


async def chat_blocker(session):
    """离开沟通页之前只读检查一次（与 browser_errands._chat_blocker 同形）：返回 None／'draft'／'unreadable'；登录、验证、风险提示、弹窗按页面级问题报出。
    当前不在沟通页（没有可丢的草稿）时直接放行。"""
    try:page = liepin_chat._selection_page(session)
    except liepin_chat.ChatSelectionUnavailable:return None
    try:state = await liepin_chat._bound_read(page, liepin_chat.RECOVERY_GUARD_JS)
    except (RuntimeError, TimeoutError, liepin_chat.ChatSelectionUnavailable):return 'unreadable'
    if not isinstance(state, dict):return 'unreadable'
    liepin_chat._check_state(session, state)
    return 'draft' if state.get('has_draft') else None
