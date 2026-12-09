"""猎聘收到的附件简历（12-07 陈姓候选人现场）：点会话里候选人发来的“附件简历”，弹出“附件预览”，取原文件后只点预览自己的关闭。

由 resume_archive.capture 调用（它负责监听下载与文件响应、存档）；这里只管三个点击，每个点击前当场核对：
- 打开：resume_selector（liepin-attachment:<序号>）指向的那一项还在、可见、文字恰为“附件简历”、在对方发来的消息里；点后有上限地等预览弹出，弹不出报错不下载。
- 下载：预览唯一、标题栏恰好三个图标时点第一个（下载）；对不上不点。
- 关闭：标题栏最后一个图标（关闭），不受页面预算限制（收尾）；关不掉再按 Esc；仍关不掉由之后的读取按看不懂的弹窗停下。
不点预览底部的按钮，不碰其他卡片。

在线简历（12-08 张先生现场）：候选人点头后发来的卡片只有“在线简历”一项，点它在新标签页打开简历详情（/resume/showresumedetail，初筛读的同一页）。
read_online 点前同样当场核对这一项；只认恰好一个新开的简历标签页，网址里的 res_id_encode 与候选人记录对不上就关掉、不读；读正文（与初筛同一写法，不读姓名和联系方式块）、
整页截图，收尾关掉标签页（不受页面预算限制）。详情页上的按钮（登记表 resume.actions 里的写入、付费类）一个不点。
"""
from __future__ import annotations

import asyncio
import json
import re

from . import liepin_chat
from .liepin_selectors import inject, selector
from .pacing import lognormal
from .sourcing import SourcingError

RESUME_ITEM_TEXT = '附件简历'
ONLINE_ITEM_TEXT = '在线简历'
SHOT_TIMEOUT_MS = 30000
PREVIEW_ICONS = 3  # 下载、放大、关闭
PREVIEW_WAIT_READS = 6
_REF = re.compile(r'liepin-attachment:(\d+)')

ITEM_JS = inject(r'''((k)=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const e=Array.from(document.querySelectorAll('@@chat.attachment_item@@'))[k];if(!e)return {ok:false};
 const t=String(((e.querySelector('@@chat.attachment_item_text@@')||e).innerText)||'').replace(/\s+/g,'');
 const body=e.closest('@@chat.message_body@@');const inbound=!!body&&!body.matches('@@chat.message_out@@');
 return {ok:vis(e)&&t===WANT&&inbound};})(INDEX)''')
PREVIEW_JS = inject(r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const boxes=Array.from(document.querySelectorAll('@@chat.resume_preview@@')).filter(vis);
 return {open:boxes.length,icons:boxes.length===1?Array.from(boxes[0].querySelectorAll('@@chat.resume_preview_icon@@')).filter(vis).length:0};})()''')


def _item_js(k, want):return ITEM_JS.replace('INDEX', str(k)).replace('WANT', json.dumps(want, ensure_ascii=False))


def index(ref):
    m = _REF.fullmatch(ref or '')
    return int(m.group(1)) if m else None


async def _read(session, js):
    return await liepin_chat._bound_read(liepin_chat._selection_page(session), js) or {}


async def preview_state(session):return await _read(session, PREVIEW_JS)


async def open_preview(session, ref):
    k = index(ref)
    if k is None:raise SourcingError('附件简历入口无法定位，未点击')
    loc = session.page.locator(selector('chat.attachment_item')).nth(k)
    async def click():
        if not (await _read(session, _item_js(k, RESUME_ITEM_TEXT))).get('ok'):raise SourcingError('附件简历入口已变化，未点击')
        if await loc.count() != 1:raise SourcingError('附件简历入口不唯一，未点击')
        await asyncio.wait_for(loc.click(timeout=5000), timeout=12)
    await session._act('click', click)
    for _ in range(PREVIEW_WAIT_READS):
        await asyncio.sleep(lognormal(.8, .4, .3, 2.5))
        if (await preview_state(session)).get('open') == 1:return True
    raise SourcingError('点了附件简历但没看到附件预览，未下载')


async def download(session):
    state = await preview_state(session)
    if state.get('open') != 1 or state.get('icons') != PREVIEW_ICONS:raise SourcingError('附件预览的图标对不上，未点下载')
    loc = session.page.locator(selector('chat.resume_preview_icon')).nth(0)
    await session._act('click', lambda: loc.click(timeout=5000))


async def close_preview(session):
    """收尾关闭预览；返回是否已经没有预览。"""
    state = await preview_state(session)
    if not state.get('open'):return True
    if state.get('open') == 1 and state.get('icons') == PREVIEW_ICONS:
        loc = session.page.locator(selector('chat.resume_preview_icon')).nth(PREVIEW_ICONS - 1)
        try:await (getattr(session, 'act_exempt', None) or session._act)('click', lambda: loc.click(timeout=5000))
        except Exception:pass
        await asyncio.sleep(lognormal(.6, .3, .3, 1.5))
        if not (await preview_state(session)).get('open'):return True
    try:await session.press_key('Escape')
    except Exception:pass
    await asyncio.sleep(lognormal(.6, .3, .3, 1.5))
    return not (await preview_state(session)).get('open')


async def read_online(session, ref, candidate_id):
    """点会话里的“在线简历”，读新标签页里的简历详情；返回 {'text': 正文, 'png': 整页截图}。对不上抛 SourcingError（不重试），开过的标签页一律关掉。"""
    from . import liepin_search as ls
    k = index(ref)
    if k is None:raise SourcingError('在线简历入口无法定位，未点击')
    ls._room(session, ls.DETAIL_NAV_NEED)
    loc = session.page.locator(selector('chat.attachment_item')).nth(k)
    before = {id(p) for p in list(getattr(session.context, 'pages', []) or [])}
    async def click():
        if not (await _read(session, _item_js(k, ONLINE_ITEM_TEXT))).get('ok'):raise SourcingError('在线简历入口已变化，未点击')
        if await loc.count() != 1:raise SourcingError('在线简历入口不唯一，未点击')
        await asyncio.wait_for(loc.click(timeout=5000), timeout=12)
    await session._act('navigate', click)  # 新开标签页，按一次整页跳转计预算
    detail, opened = await ls._new_tab(session, before)
    try:
        if detail is None:raise SourcingError('点了在线简历但没有出现唯一的简历标签页，未读取')
        expected = candidate_id[len('liepin-res:'):] if str(candidate_id).startswith('liepin-res:') else None
        res_id = ls._res_id(detail.url)
        if res_id is None or (expected is not None and res_id != expected):raise SourcingError('打开的在线简历与这位候选人对不上，未读取')
        await ls._guard(session, detail, ls.RESUME_PATH)
        value = await ls._until(detail, ls.RESUME_PATH, ls.OVERVIEW_JS, lambda v: isinstance(v, dict) and v.get('ready'))
        text = str((value or {}).get('text') or '').strip() if isinstance(value, dict) else ''
        if not text:raise SourcingError('在线简历没读到正文，未归档')
        await ls._guard(session, detail, ls.RESUME_PATH)
        png = await asyncio.wait_for(detail.screenshot(full_page=True, type='png', timeout=SHOT_TIMEOUT_MS), timeout=SHOT_TIMEOUT_MS / 1000 + 10)
        return {'text': text, 'png': png}
    finally:
        for p in opened:
            if p is session.page or p.is_closed() or liepin_chat.is_chat_page(p):continue
            try:await ls._wind_down(session, lambda p=p: session._act('close_tab', lambda: p.close()))
            except Exception:pass
