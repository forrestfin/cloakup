# 12-07 陈姓候选人现场：猎聘候选人发来附件简历卡片。系统点“附件简历”弹出附件预览，取 PDF 原文件（预览里的文件响应或点下载），只点预览自己的关闭；
# 页面上的头像等图片不当简历；附件预览对不上不点。
from types import SimpleNamespace as NS

import pytest

from cloakup import liepin_chat as lc, liepin_resume as lr, resume_archive as ar
from cloakup.sourcing import CaseStore
from tests.liepin_dom import fixture
from tests.test_liepin_chat import BING, Page, add, resume_card, writable  # noqa: F401

PREVIEW = ('<div class="ant-im-modal-root"><div class="ant-im-modal-wrap"><div class="ant-im-modal ant-im-modal-confirm im-ui-preview-resume-attachment-modal-box"><div class="ant-im-modal-content">'
           '<span class="ant-im-modal-confirm-title"><div class="im-ui-preview-modal-title-box"><span>附件预览</span><div class="ant-im-space">'
           '<div class="ant-im-space-item"><a><div class="im-ui-new-window-open"><svg></svg></div></a></div>'
           '<div class="ant-im-space-item"><div class="im-ui-new-window-open"><svg></svg></div></div>'
           '<div class="ant-im-space-item"><div class="im-ui-new-window-open"><svg></svg></div></div></div></div></span>'
           '<div class="ant-im-modal-confirm-content"><iframe></iframe></div><div class="ant-im-modal-confirm-btns"><button class="ant-im-btn ant-im-btn-primary"><span>好</span></button></div></div></div></div></div>')


class Emitter:
    def __init__(self):self.events = {}
    def on(self, event, fn):self.events.setdefault(event, []).append(fn)
    def remove_listener(self, event, fn):self.events[event].remove(fn)


class LPage(Page, Emitter):
    def __init__(self, html):Page.__init__(self, html);Emitter.__init__(self)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real = ar.asyncio.sleep
    async def sleep(_):await real(0)  # 让出一次，文件响应的收集任务得以运行
    monkeypatch.setattr(lr.asyncio, 'sleep', sleep);monkeypatch.setattr(ar.asyncio, 'sleep', sleep);monkeypatch.setattr(lc.asyncio, 'sleep', sleep)


def setup(tmp_path, on_open, on_download=None):
    store = CaseStore(tmp_path)
    case = store.create('https://h.liepin.com/job/showlistpage', '测试职位A');case['platform'] = 'liepin'
    p = store.add_candidate(case, 'liepin-res:p1', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '经历'})
    p['conversation'] = {'chat_id': BING, 'receiver': '候选人丙', 'job_title': '测试职位A'};store.save(case)
    page = LPage(fixture('chat_inbound.html'));add(page, resume_card('这是我的简历'))
    context = Emitter();context.pages = [page]
    item, icon = lc.selector('chat.attachment_item'), lc.selector('chat.resume_preview_icon')
    def click(sel, index):
        if sel == item:page.html = page.html.replace('</body>', PREVIEW + '</body>');on_open(context, page)
        elif sel == icon and index == 0 and on_download:on_download(context, page)
        elif sel == icon and index == 2:page.html = page.html.replace(PREVIEW, '')
    page.on_click = click
    acts, keys = [], []
    async def act(kind, fn):acts.append(kind);return await fn()
    async def press(key):keys.append(key)
    session = NS(page=page, context=context, platform='liepin', _act=act, press_key=press)
    async def checkpoint(*a):pass
    return NS(store=store, case=case, person=p, page=page, session=session, manager=NS(cases=store, checkpoint=checkpoint), item=item, icon=icon, acts=acts, keys=keys)


def response(page, body, ctype='application/pdf'):
    class R:
        status = 200;headers = {'content-type': ctype};frame = NS(page=page)
        async def body(self):return body
    return R()


async def capture(env):
    snap = await lc.read_conversation(env.session, BING, '候选人丙', '测试职位A')
    msg = snap['messages'][-1];assert msg['resume']
    env.store.attach_resume(env.case, env.person['id'], 'platform-message:' + msg['external_id'])
    await ar.capture(env.manager, {'id': 'run'}, env.session, env.case['id'], env.person['id'], snap)
    return env.store.candidate(env.store.load(env.case['id']), env.person['id']), msg


async def test_pdf_in_preview_is_archived_and_preview_closed(tmp_path, writable):
    env = setup(tmp_path, lambda ctx, page: [fn(response(page, b'%PDF-1.4 liepin resume')) for fn in ctx.events['response']])
    saved, msg = await capture(env)
    assert [ar.read_file(env.store, f['id'])[1] for f in saved['resume_files']] == [b'%PDF-1.4 liepin resume']
    assert saved['resume_archives']['platform-message:' + msg['external_id']]['status'] == 'archived'
    assert env.page.clicks == [(env.item, 1), (env.icon, 2)] and 'resume-attachment-modal-box' not in env.page.html and env.keys == []
    assert not env.session.context.events['response']


async def test_download_icon_used_when_preview_returns_no_pdf(tmp_path, writable):
    pdf = tmp_path / 'x.pdf';pdf.write_bytes(b'%PDF-1.4 downloaded')
    class Download:
        suggested_filename = '简历.pdf'
        async def path(self):return str(pdf)
    env = setup(tmp_path, lambda ctx, page: None, lambda ctx, page: [fn(Download()) for fn in page.events['download']])
    saved, _ = await capture(env)
    assert [ar.read_file(env.store, f['id'])[1] for f in saved['resume_files']] == [b'%PDF-1.4 downloaded']
    assert env.page.clicks == [(env.item, 1), (env.icon, 0), (env.icon, 2)]


async def test_image_responses_are_not_taken_as_resume(tmp_path, writable):
    # 猎聘页面头像是 jpg：只收到图片响应时不存档，记失败（attention 生成待办），预览照样关掉。
    env = setup(tmp_path, lambda ctx, page: [fn(response(page, b'\xff\xd8\xff avatar', 'image/jpeg')) for fn in ctx.events['response']])
    saved, msg = await capture(env)
    assert not saved.get('resume_files') and saved['resume_archives']['platform-message:' + msg['external_id']]['status'] == 'failed'
    assert 'resume-attachment-modal-box' not in env.page.html


async def test_changed_entry_or_unexpected_preview_is_never_clicked(tmp_path, writable):
    env = setup(tmp_path, lambda ctx, page: None)
    env.page.html = env.page.html.replace('>附件简历<', '>在线简历<')
    with pytest.raises(Exception):await lr.open_preview(env.session, 'liepin-attachment:1')
    assert env.page.clicks == []
    env.page.html = env.page.html.replace('</body>', PREVIEW.replace('<div class="ant-im-space-item"><div class="im-ui-new-window-open"><svg></svg></div></div>', '', 1) + '</body>')
    with pytest.raises(Exception):await lr.download(env.session)
    assert env.page.clicks == [] and not await lr.close_preview(env.session) and env.keys == ['Escape']
