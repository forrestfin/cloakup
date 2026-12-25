# 11-29 猎聘第 2 批 Task 6：猎聘的登录、验证、风险检查。首页常驻合规公告（页面内嵌的 antd 提示条）里有多处“违规”，
# 它命中通用的提示位置（[role="alert"]），不排除的话每次打开首页都会按硬风控即停。公告区域排除，弹窗里的风险词照常判定。
from types import SimpleNamespace as NS

from cloakup import access, liepin_access as la
from tests.liepin_dom import evaluate, fixture, run

MODAL = ('<div class="ant-modal-root"><div class="ant-modal-mask"></div><div tabindex="-1" class="ant-modal-wrap" role="dialog"><div role="document" class="ant-modal" aria-modal="true">'
         '<div class="ant-modal-content"><div class="ant-modal-header"><div class="ant-modal-title">{title}</div></div><div class="ant-modal-body">{body}</div>'
         '<div class="ant-modal-footer"><button type="button" class="ant-btn ant-btn-primary"><span>确定</span></button></div></div></div></div></div>')


def with_modal(page, title, body):
    return fixture(page).replace('</body>', MODAL.format(title=title, body=body) + '</body>')


def obs(url='https://h.liepin.com/im/showmsgnewpage', labels=('首页', '沟通', '找人', '职位'), **raw):
    return NS(url=url, title='猎聘', elements=[NS(label=t, tag='a', raw={}) for t in labels], raw=raw, screenshot=None)


def page_obs(html, url='https://h.liepin.com/', labels=('首页', '沟通', '找人', '职位')):
    """把夹具当成一次 observe：风险检查脚本与弹窗脚本在假 DOM 里跑出来的结果放进 raw。"""
    raw = {'risk_notice': evaluate(html, la.RISK_NOTICE_JS, url), 'risk_flash': None, **evaluate(html, la.STATE_JS, url)}
    return obs(url, labels, **raw)


def test_home_notice_violation_word_not_risk():
    html = fixture('home_notice.html')
    assert '违规' in html
    # 不排除公告时，通用检查会把常驻公告当成风险提示（这正是要避免的）。
    assert evaluate(html, access.RISK_NOTICE_JS) == '违规'
    o = page_obs(html)
    assert la.risk_notice(o) is None and la.risk_source(o) is None and la.unknown_dialog(o) is None
    assert la.risk_suspect(o) is None and not la.login_required(o) and la.access_ready(o)


def test_dialog_violation_word_is_hard_risk():
    for html in (fixture('risk_dialog.html'), with_modal('home_notice.html', '系统提示', '您的账号因违规操作被限制使用')):
        o = page_obs(html)
        assert la.risk_notice(o) in access.HARD_RISK_NOTICES and access.risk_level(la.risk_notice(o)) == 'hard'
        assert la.risk_source(o) == 'surface' and not la.access_ready(o)
        # 风险弹窗是已知弹窗：走风险即停，不再当成看不懂的弹窗。
        assert la.unknown_dialog(o) is None
    # 一般风控词同样只认弹窗。
    o = page_obs(with_modal('chat_list.html', '提示', '操作过于频繁，请稍后再试'), 'https://h.liepin.com/im/showmsgnewpage')
    assert la.risk_notice(o) == '操作过于频繁' and access.risk_level('操作过于频繁') == 'general'


def test_candidate_text_with_risk_words_is_not_a_notice():
    # 会话行、会话区里候选人写的同样字样不算风险提示（候选人区域与 BOSS 一样排除）。
    html = fixture('chat_read.html').replace('可以的，请问工作地点在哪？', '我们部门做违规检测，环境存在异常时我负责').replace('合作推荐一下？', '<span class="im-ui-notice">账号违规了吗</span>')
    assert evaluate(html, access.RISK_NOTICE_JS, 'https://h.liepin.com/im/showmsgnewpage') == '违规'
    o = page_obs(html, 'https://h.liepin.com/im/showmsgnewpage')
    assert la.risk_notice(o) is None


def test_kicked_offline_is_login_required():
    html = with_modal('chat_list.html', '提示', '您的账号已在其他设备登录，请重新登录')
    o = page_obs(html, 'https://h.liepin.com/im/showmsgnewpage')
    assert la.login_required(o) and not la.access_ready(o) and la.unknown_dialog(o) is None and la.risk_notice(o) is None
    # 11-29 审阅修复 A1b：标题或正文带“下线”的弹窗按风险提示即停（猎聘真实字样没见过，不当成普通的登录失效等它自己恢复）。
    o = page_obs(with_modal('chat_list.html', '下线通知', '您的账号已在其他设备登录，请重新登录'), 'https://h.liepin.com/im/showmsgnewpage')
    assert la.risk_notice(o) == '下线' and access.risk_level('下线') == 'hard' and la.unknown_dialog(o) is None
    # 登录页：网址或页面特征。
    login = fixture('login.html')
    url = 'https://h.liepin.com/account/login'
    assert 'content="' + url + '"' in login
    assert la.login_required(page_obs(login, url, ('扫码登录', '密码登录')))
    assert la.login_required(obs(url, ()))
    assert la.login_required(obs('https://passport.liepin.com/', ()))
    assert la.login_required(obs('https://h.liepin.com/', ('扫码登录',)))
    assert la.login_required(NS(url='https://h.liepin.com/', elements=[NS(label='', raw={'type': 'password'})], raw={}))
    assert not la.login_required(obs())
    # 别的网站的登录页不算猎聘掉登录。
    assert not la.login_required(obs('https://www.zhipin.com/web/user/', ('扫码登录',)))


def test_unknown_dialog_returns_title():
    o = page_obs(fixture('unknown_dialog.html'), 'https://h.liepin.com/im/showmsgnewpage')
    assert la.unknown_dialog(o) == '温馨提示'
    assert la.risk_notice(o) is None and not la.login_required(o) and not la.access_ready(o)
    # 没有弹窗的页面、只有常驻公告的首页都没有看不懂的弹窗。
    for page in ('chat_list.html', 'chat_read.html', 'jobs.html', 'home_notice.html'):assert la.unknown_dialog(page_obs(fixture(page))) is None, page
    # 没有标题的弹窗用固定文字，不取正文（Task 7 裁定：标题会进暂停原因、待办和日志）。
    html = fixture('chat_list.html').replace('</body>', '<div role="dialog" aria-modal="true"><div>请先完善示例资料再继续</div><button>好</button></div></body>')
    assert la.unknown_dialog(page_obs(html)) == '未识别的弹窗'
    # 隐藏的弹窗不算。
    hidden = fixture('unknown_dialog.html').replace('class="ant-modal-root"', 'class="ant-modal-root" style="display:none"')
    assert la.unknown_dialog(page_obs(hidden)) is None
    assert la.unknown_dialog({'unknown_dialog': '温馨提示'}) == '温馨提示' and la.unknown_dialog(obs()) is None


def test_liepin_recorder_skips_notice_area():
    # 公告随页面加载出现（新增节点）：记录器不记；之后弹出的风险弹窗照常记下（硬风控优先）。
    flash, install = access.risk_scripts(la.host_pattern, la.risk_exclude)
    assert (flash, install) == (la.RISK_FLASH_JS, la.RISK_RECORDER_JS)
    out = run(r'''
const {body}=setup(V.empty,'https://h.liepin.com/');
const first=eval(V.flash);
const ob=OBSERVERS[0];
const page=parseHTML(V.home).querySelector('body');
const sections=page.children.filter(c=>c.nodeType===1);
for(const s of sections){body.append(s);ob.cb([{type:'childList',addedNodes:[s]}])}
const notice=body.querySelector('[role="alert"]');ob.cb([{type:'attributes',target:notice}]);
const after_notice=eval(V.flash);
const modal=parseHTML(V.modal).querySelector('.ant-modal-root');body.append(modal);ob.cb([{type:'childList',addedNodes:[modal]}]);
modal.remove();
const after_modal=eval(V.flash);
return {first,installed:OBSERVERS.length,after_notice,after_modal};''',
              empty='<html><body></body></html>', home=fixture('home_notice.html'), flash=flash,
              modal=MODAL.format(title='系统提示', body='检测到违规操作，部分功能限制使用'))
    assert out == {'first': None, 'installed': 1, 'after_notice': None, 'after_modal': '违规'}
    # 不排除公告的记录器会把常驻公告记成风险（对照）。
    plain, _ = access.risk_scripts(la.host_pattern)
    out = run(r'''
const {body}=setup(V.empty,'https://h.liepin.com/');eval(V.flash);const ob=OBSERVERS[0];
const page=parseHTML(V.home).querySelector('body');
for(const s of page.children.filter(c=>c.nodeType===1)){body.append(s);ob.cb([{type:'childList',addedNodes:[s]}])}
return eval(V.flash);''', empty='<html><body></body></html>', home=fixture('home_notice.html'), flash=plain)
    assert out == '违规'


def test_liepin_access_hooks_and_host():
    assert la.host_pattern == r'(^|\.)liepin\.com$'
    assert la.is_url('https://h.liepin.com/im/showmsgnewpage') and la.is_url('https://liepin.com/') and not la.is_url('https://www.zhipin.com/') and not la.is_url('https://notliepin.com/')
    assert la.verification_required(obs(challenge=['https://captcha.example/'])) and not la.verification_required(obs())
    assert la.access_ready(obs()) and not la.access_ready(obs(labels=())) and not la.access_ready(obs('https://www.zhipin.com/web/chat/index'))
    assert not la.access_ready(obs(challenge=['x'])) and not la.access_ready(obs(risk_flash='外挂'))
    assert la.risk_notice(obs(risk_notice='操作过于频繁', risk_flash='外挂')) == '外挂' and la.risk_source(obs(risk_flash='外挂')) == 'flash'
    assert la.risk_suspect(obs(risk_suspect='环境存在异常')) == '环境存在异常' and la.risk_suspect(obs(risk_suspect='环境存在异常', risk_notice='外挂')) is None
    assert la.risk_suspect(obs(risk_suspect='别的词')) is None
    # 恢复登录只针对旧的寻访探索任务，与 BOSS 同一判断。
    assert la.can_recover_login is access.can_recover_login
    # 页面脚本只读。
    for js in (la.RISK_NOTICE_JS, la.STATE_JS, la.RISK_FLASH_JS, la.RISK_RECORDER_JS):
        for word in ('click(', 'scrollIntoView', 'dispatchEvent', 'focus(', '.value=', 'innerHTML=', 'setAttribute', 'createElement', 'location.href=', 'reload(', 'fetch('):
            assert word not in js, word


def test_unknown_dialog_title_only_from_modal_title_and_redacted():
    # 控制方裁定（Task 7）：进暂停原因、待办、日志的弹窗标题只取 .ant-modal-title（最多 40 字）并经 redact；没有标题用固定文字，不取弹窗正文。
    body_only = fixture('chat_list.html').replace('</body>', '<div role="dialog" aria-modal="true"><div class="dialog-title-x">候选人甲 13812345678</div><div>请联系 13812345678</div></div></body>')
    assert la.unknown_dialog(page_obs(body_only)) == '未识别的弹窗'
    # 11-29 终审 Minor 10：redact 隐不掉没有称呼的人名，标题只在全由固定界面用词（DIALOG_TITLES）组成时才用，否则一律固定文字。
    titled = with_modal('chat_list.html', '请联系 13812345678 或 a@b.com', '正文')
    assert la.unknown_dialog(page_obs(titled)) == '未识别的弹窗'
    long = with_modal('chat_list.html', '提' * 60, '正文')
    assert la.unknown_dialog(page_obs(long)) == '未识别的弹窗'
    assert la.unknown_dialog({'unknown_dialog': '电话 13812345678'}) == '未识别的弹窗'
    assert la.unknown_dialog(page_obs(with_modal('chat_list.html', '张伟', '正文'))) == '未识别的弹窗'
    assert la.unknown_dialog(page_obs(with_modal('chat_list.html', '新消息 张伟', '正文'))) == '未识别的弹窗'
    assert la.unknown_dialog(page_obs(with_modal('chat_list.html', '系统提示', '正文'))) == '系统提示'
    assert la.unknown_dialog({'unknown_dialog': ' 温馨提示 '}) == '温馨提示' and la.unknown_dialog({'unknown_dialog': '系统 通知'}) == '系统 通知'


def test_risk_suspect_ignores_notice_by_node_not_by_text_split():
    # 控制方裁定（Task 7）：Chromium 里公告区域自己的 innerText 和它在整页 innerText 里的样子（换行、空白）可能不同，按文字切掉会漏；
    # 改为只看不在公告区域里的文本节点。
    html = fixture('home_notice.html')
    # 模拟 Chromium：整页 innerText 里公告文字被拆成多行（链接、块级元素前后多出换行），和公告自身的 innerText 对不上。
    program = ('setup(V.html,V.url);const n=document.querySelector(V.notice);const s=n.innerText.trim();const b=document.body;const all=b.innerText;'
               "if(!all.includes(s))throw new Error('fixture');Object.defineProperty(b,'innerText',{get:()=>all.split(s).join(s.replace(/[，；]/g,m=>m+'\\n'))});return eval(V.snippet);")
    out = run(program, html=html, url='https://h.liepin.com/', notice=la.selector('areas.notice'), snippet=la.STATE_JS)
    assert out['risk_suspect'] is None
    # 公告以外的页面文字里有风险词：照常兜底提醒（不暂停）。
    extra = html.replace('</body>', '<div class="tips">您的账号存在违规风险</div></body>')
    assert evaluate(extra, la.STATE_JS)['risk_suspect'] == '违规'
    # 隐藏的文字不算。
    hidden = html.replace('</body>', '<div style="display:none">违规</div></body>')
    assert evaluate(hidden, la.STATE_JS)['risk_suspect'] is None


def test_risk_suspect_skips_candidate_areas():
    # 11-29 猎聘第 2 批 Task 9（A6）：整页兜底的文本节点遍历同时跳过候选人区域（会话列表、会话区、右侧面板）：
    # 候选人消息、资料里含“违规”不算疑似风险提示；候选人区域以外的页面文字照常兜底提醒。
    html = fixture('chat_read.html')
    for area in ('im-ui-chat-container', 'im-ui-pro-slide'):
        if f'class="{area}' not in html:continue
        planted = html.replace(f'class="{area}', f'class="{area}" data-x="1', 1).replace('data-x="1"', 'data-x="1"><span>有人说过违规</span><span', 1)
        assert '有人说过违规' in planted and evaluate(planted, la.STATE_JS)['risk_suspect'] is None, area
    listed = fixture('chat_list.html').replace('class="im-ui-last-message"', 'class="im-ui-last-message">候选人：前公司违规裁员<span', 1)
    assert '违规裁员' in listed and evaluate(listed, la.STATE_JS)['risk_suspect'] is None
    outside = fixture('chat_list.html').replace('</body>', '<div class="tips">您的账号存在违规风险</div></body>')
    assert evaluate(outside, la.STATE_JS)['risk_suspect'] == '违规'


# ---- 11-29 猎聘第 2 批终审 Important 4（控制方裁定）：页面内嵌 antd 警告条只在猎聘首页（根路径、/mainpage/show）排除；
# 其他猎聘页面上内嵌提示条里的风险词照常算风险提示；弹窗不因为里面有提示条就整个跳过。候选人区域照旧排除。
CHAT = 'https://h.liepin.com/im/showmsgnewpage'
POPUP = '<div role="dialog" class="x-pop"><div class="x-pop-body"><div class="ant-alert ant-alert-warning" role="alert"><div class="ant-alert-message">您的账号因违规操作被限制</div></div></div></div>'


def test_home_notice_excluded_only_on_home_paths():
    html = fixture('home_notice.html')
    for url in ('https://h.liepin.com/', 'https://h.liepin.com/mainpage/show', 'https://h.liepin.com/mainpage/show/'):
        o = page_obs(html, url)
        assert la.risk_notice(o) is None and la.risk_suspect(o) is None, url
    # 同样的提示条出现在沟通页、职位页：照常算风险提示（违规属硬风控）。
    for url in (CHAT, 'https://h.liepin.com/job/showlistpage'):
        o = page_obs(html, url)
        assert la.risk_notice(o) == '违规' and access.risk_level('违规') == 'hard' and not la.access_ready(o), url
    on_chat = fixture('chat_list.html').replace('</body>', '<div class="ant-alert ant-alert-warning" role="alert">平台提示：请勿发布违规信息</div></body>')
    assert la.risk_notice(page_obs(on_chat, CHAT)) == '违规'


def test_dialog_containing_an_inline_alert_is_not_skipped():
    # 非 antd 弹窗里有提示条：首页上也不整个跳过，弹窗里的风险词照常判定。
    for page, url in (('home_notice.html', 'https://h.liepin.com/'), ('chat_list.html', CHAT)):
        html = fixture(page).replace('</body>', POPUP + '</body>')
        assert la.risk_notice(page_obs(html, url)) == '违规', page


def test_recorder_records_the_inline_alert_off_the_home_page():
    flash, _ = access.risk_scripts(la.host_pattern, la.risk_exclude)
    program = r'''
const {body}=setup(V.empty,V.url);eval(V.flash);const ob=OBSERVERS[0];
const page=parseHTML(V.home).querySelector('body');
for(const s of page.children.filter(c=>c.nodeType===1)){body.append(s);ob.cb([{type:'childList',addedNodes:[s]}])}
return eval(V.flash);'''
    assert run(program, empty='<html><body></body></html>', home=fixture('home_notice.html'), flash=flash, url='https://h.liepin.com/') is None
    assert run(program, empty='<html><body></body></html>', home=fixture('home_notice.html'), flash=flash, url=CHAT) == '违规'


def test_boss_scripts_unchanged_by_the_liepin_exclusion():
    assert access.risk_notice_script() == access.RISK_NOTICE_JS and access.risk_scripts(access.BOSS_HOST_PATTERN) == (access.RISK_FLASH_JS, access.RISK_RECORDER_JS)


# ---- 11-29 猎聘审阅修复 A1／A2（BOSS 11-28 被警告后）：猎聘真实风控字样没见过，宁可多停。
# 弹窗、提示框里出现猎聘另加的可疑词（EXTRA_RISK_WORDS）按硬风控即停；模态弹窗不限字数；标题带可疑词的弹窗不再只是“看不懂的弹窗”。
LONG = '为了给您提供更好的服务，平台近期对部分功能做了调整，详情请查看帮助中心的说明。' * 8


def test_extra_risk_words_in_dialogs_and_notices_stop_as_hard():
    assert {'风险', '异常', '警告', '频繁', '冻结', '安全验证', '安全风险', '下线', '限制', '违规', '封禁', '外挂', '第三方'} <= set(la.EXTRA_RISK_WORDS)
    for title, body, word in (('提示', '检测到您的账号存在安全风险，部分功能暂不可用', '安全风险'), ('提示', '您的操作太频繁了', '频繁'), ('提示', '账号已被冻结', '冻结'),
                              ('系统提示', '请完成安全验证后继续', '安全验证'), ('提示', '请勿使用第三方软件', '第三方'), ('提示', '当前功能受到限制', '限制')):
        o = page_obs(with_modal('chat_list.html', title, body), CHAT)
        assert la.risk_notice(o) == word and access.risk_level(word) == 'hard' and la.risk_source(o) == 'surface', body
        assert la.unknown_dialog(o) is None and not la.access_ready(o)
    # 原先只是“看得懂的标题”的几个：现在一律风险即停，不再只显示标题。
    for title in ('风险提示', '账号异常', '警告', '下线通知', '安全验证'):
        o = page_obs(with_modal('chat_list.html', title, '请查看详情。'), CHAT)
        assert la.risk_notice(o) and access.risk_level(la.risk_notice(o)) == 'hard' and la.unknown_dialog(o) is None, title
        assert title not in la.DIALOG_TITLES
        # 页面脚本没认出来时（例如弹窗被别的规则跳过），标题里的可疑词在 Python 一侧同样按风险处理。
        assert la.risk_notice({'unknown_dialog': title}) and la.unknown_dialog({'unknown_dialog': title}) is None, title
    # 提示框（不是弹窗）里的可疑词同样即停。
    toast = fixture('chat_list.html').replace('</body>', '<div class="ant-message-notice"><span>网络异常，请稍后再试</span></div></body>')
    assert la.risk_notice(page_obs(toast, CHAT)) == '异常'
    # 通用词表里的一般风控词保持原级别；同一个弹窗里还有另加的词时按硬风控。
    assert la.risk_notice(page_obs(with_modal('chat_list.html', '提示', '操作过于频繁，请稍后再试'), CHAT)) == '操作过于频繁'
    assert access.risk_level(la.risk_notice(page_obs(with_modal('chat_list.html', '提示', '操作过于频繁，账号有风险'), CHAT))) == 'hard'
    # 不含可疑词的弹窗仍是看不懂的弹窗。
    o = page_obs(fixture('unknown_dialog.html'), CHAT)
    assert la.risk_notice(o) is None and la.unknown_dialog(o) == '温馨提示'


def test_long_modal_with_risk_words_is_not_skipped_by_the_length_limit():
    # A1c：超过 200 字的模态弹窗里的风险词照常算（通用脚本的 200 字限制会放过它）；不是弹窗的长文字区域仍按 200 字限制。
    html = with_modal('chat_list.html', '提示', LONG + '您的账号因违规操作被限制使用。' + LONG)
    assert len(LONG) > 200 and evaluate(html, access.RISK_NOTICE_JS, CHAT) is None
    o = page_obs(html, CHAT)
    assert la.risk_notice(o) in ('违规', '限制使用') and la.unknown_dialog(o) is None
    assert la.risk_notice(page_obs(with_modal('chat_list.html', '提示', LONG + '存在风险' + LONG), CHAT)) == '风险'
    plain = fixture('chat_list.html').replace('</body>', '<div class="x-notice-board">' + LONG + '存在风险' + LONG + '</div></body>')
    assert la.risk_notice(page_obs(plain, CHAT)) is None
    # 记录器同样记下一闪而过的长弹窗。
    flash, _ = access.risk_scripts(la.host_pattern, la.risk_exclude)
    out = run(r'''
const {body}=setup(V.empty,V.url);eval(V.flash);const ob=OBSERVERS[0];
const modal=parseHTML(V.modal).querySelector('.ant-modal-root');body.append(modal);ob.cb([{type:'childList',addedNodes:[modal]}]);modal.remove();
return eval(V.flash);''', empty='<html><body></body></html>', url=CHAT, flash=flash, modal=MODAL.format(title='提示', body=LONG + '账号已被冻结' + LONG))
    assert out == '冻结'


def test_candidate_text_with_extra_risk_words_is_not_a_notice():
    # 候选人消息、会话行、右侧资料里的“风险／异常／限制”等不算（只认弹窗和提示框，候选人区域照旧排除）。
    html = fixture('chat_read.html').replace('可以的，请问工作地点在哪？', '我负责风险控制和异常处理，受限制较多，也做过第三方对接').replace('合作推荐一下？', '<span class="im-ui-notice">账号有风险警告</span>')
    assert '风险控制' in html
    o = page_obs(html, CHAT)
    assert la.risk_notice(o) is None and la.risk_suspect(o) is None
    listed = fixture('chat_list.html').replace('class="im-ui-last-message"', 'class="im-ui-last-message">候选人：上家公司被冻结账户，频繁加班<span', 1)
    assert '冻结账户' in listed and la.risk_notice(page_obs(listed, CHAT)) is None
    # 现有夹具（没有弹窗的正常页面）都不误停。
    for page, url in (('chat_list.html', CHAT), ('chat_read.html', CHAT), ('jobs.html', 'https://h.liepin.com/job/showlistpage'), ('home_notice.html', 'https://h.liepin.com/')):
        o = page_obs(fixture(page), url)
        assert la.risk_notice(o) is None and la.unknown_dialog(o) is None, page


def test_home_standing_notice_is_pinned_by_its_exact_text():
    # A2：首页常驻公告按规范化后的原文认（liepin_selectors.HOME_NOTICE_TEXTS）；同一位置换了别的文字就不再跳过。
    html = fixture('home_notice.html')
    home = 'https://h.liepin.com/'
    norm = evaluate(html, "(document.querySelector(" + repr(la.selector('areas.notice')) + ").innerText||'').replace(/\\s+/g,'')", home)
    assert norm in la.HOME_NOTICE_TEXTS and '违规' in norm
    o = page_obs(html, home)
    assert la.risk_notice(o) is None and la.unknown_dialog(o) is None and la.risk_suspect(o) is None and la.access_ready(o)
    # 同一位置换成带风险词的别的文字：按风险提示即停。
    changed = html.replace('请各企业严格合规经营', '您的账号近期存在违规行为，已被限制使用')
    o = page_obs(changed, home)
    assert la.risk_notice(o) in access.HARD_RISK_NOTICES and not la.access_ready(o)
    warned = html.replace('为保障平台用户合法权益，猎聘对各类违法违规行为实行严格监控，严禁以任何形式发布、诱导刷单、诈骗、违规收费、博彩、招转培等违规业务信息。一经查实，将对相关账号予以封号处理；若企业未履行账号监管义务，其主体下相关企业账号亦将受到相应处置。相关规则详见', '账号存在风险，详见')
    o = page_obs(warned, home)
    assert la.risk_notice(o) and access.risk_level(la.risk_notice(o)) == 'hard'
    # 换成不含风险词的别的文字：看不懂，按只能管理员恢复的页面问题暂停。
    import re
    other = re.sub(r'<div class="ant-alert-message">.*?</div></div>', '<div class="ant-alert-message"><div>系统将于今晚升级，届时部分功能暂停服务。</div></div>', html, count=1)
    assert other != html
    o = page_obs(other, home)
    assert la.risk_notice(o) is None and la.unknown_dialog(o) == la.UNKNOWN_NOTICE_TEXT and not la.access_ready(o)
    # 记录器：原文的公告不记，换了文字的照记。
    flash, _ = access.risk_scripts(la.host_pattern, la.risk_exclude)
    program = r'''
const {body}=setup(V.empty,V.url);eval(V.flash);const ob=OBSERVERS[0];
const page=parseHTML(V.home).querySelector('body');
for(const s of page.children.filter(c=>c.nodeType===1)){body.append(s);ob.cb([{type:'childList',addedNodes:[s]}])}
return eval(V.flash);'''
    assert run(program, empty='<html><body></body></html>', home=html, flash=flash, url=home) is None
    assert run(program, empty='<html><body></body></html>', home=changed, flash=flash, url=home) in access.HARD_RISK_NOTICES


def test_boss_scripts_and_levels_unchanged_by_the_liepin_words():
    # 猎聘另加的词只进猎聘自己的页面脚本：BOSS 的脚本、词表不变。
    assert access.risk_notice_script() == access.RISK_NOTICE_JS and access.risk_scripts(access.BOSS_HOST_PATTERN) == (access.RISK_FLASH_JS, access.RISK_RECORDER_JS)
    for js in (access.RISK_NOTICE_JS, access.RISK_FLASH_JS, access.RISK_RECORDER_JS):
        assert '冻结' not in js and '安全验证' not in js and 't.length<=200' in js
    assert access.RISK_NOTICES == ('操作过于频繁', '环境存在异常', '账号存在异常', '异常访问行为', '外挂', '插件工具', '第三方工具', '违规', '封禁', '限制使用')
    assert [access.risk_level(w) for w in ('操作过于频繁', '环境存在异常', '账号存在异常')] == ['general'] * 3
    html = with_modal('chat_list.html', '提示', '账号已被冻结')
    assert evaluate(html, access.RISK_NOTICE_JS, CHAT) is None


def test_boss_access_warning_does_not_soften_the_liepin_level_12_24():
    # issue #86：BOSS 新加的“异常访问行为”是一般风控；猎聘同样的字样原来命中“异常”按硬风控，不能因此放宽。
    o = page_obs(with_modal('chat_list.html', '提示', '账号可能存在异常访问行为，请完成以下验证'), CHAT)
    assert access.risk_level(la.risk_notice(o)) == 'hard'


def test_home_notice_registered_text_is_the_real_one():
    # 11-29 管理员让打开猎聘首页核对：登记的必须是首页上真实的常驻公告原文，不再是打码夹具里的示例文字。
    real = ('为保障平台用户合法权益，猎聘对各类违法违规行为实行严格监控，严禁以任何形式发布、诱导刷单、诈骗、违规收费、博彩、招转培等违规业务信息。'
            '一经查实，将对相关账号予以封号处理；若企业未履行账号监管义务，其主体下相关企业账号亦将受到相应处置。'
            '相关规则详见《猎聘用户服务协议》《猎聘平台用户行为规范》《猎聘平台违规行为处理说明》，请各企业严格合规经营知道了')
    assert la.HOME_NOTICE_TEXTS == (real,)
