# 11-29 猎聘第 2 批 Task 6：猎聘页面定位登记表。格式同 boss_selectors；猎聘不做自动定位替换，所有条目 never_replace。
import re

import pytest

from cloakup import liepin_selectors as ls
from tests.liepin_dom import contact_dialog, count, fixture, job_dropdown, recommend_popup

REQUIRED = ('chat.row', 'chat.row_name', 'chat.row_job', 'chat.row_unread', 'chat.row_read', 'chat.header_name', 'chat.header_job',
            'chat.message', 'chat.message_out', 'chat.message_read', 'chat.editor', 'chat.send', 'areas.notice', 'privileges.outreach',
            'jobs.row', 'jobs.title')


def test_all_liepin_selectors_never_replace():
    assert ls.ENTRIES is ls.REGISTRY
    for name in REQUIRED: assert name in ls.ENTRIES, name
    for name, entry in ls.ENTRIES.items():
        assert entry['never_replace'] is True and not ls.replaceable(name), name
        assert entry['page'] in ls.PAGES and entry['use'] in ls.USES and isinstance(entry['invariants'], dict) and entry['label'], name
        assert ls.selector(name) == entry['selector']
    # 输入框、发送按钮、会话头部身份核验是发送类（本批只登记，不点击）。
    for name in ('chat.editor', 'chat.send', 'chat.header_name', 'chat.header_job'): assert ls.ENTRIES[name]['use'] == 'send', name
    # 11-30 Task 5b：写入按钮是发送类且不可点击；可点击的只有找人页条件、搜索、勾选框、卡片姓名、促销弹窗关闭和打招呼语分类标签。
    for name in ('search.card_button', 'search.save_condition', 'search.batch', 'resume.actions', 'greeting.radio', 'greeting.write'):
        assert ls.ENTRIES[name]['use'] == 'send' and not ls.ENTRIES[name].get('click'), name
    assert not any(ls.ENTRIES[n].get('click') for n in ('search.age', 'search.gender'))
    # 12-02 第 3b 批 Task 4：详情页开聊按钮单独登记为可点的发送类条目（只归 liepin_contact，按文字全等点）；详情页其余按钮（resume.actions）照旧不可点。
    assert ls.ENTRIES['contact.start']['use'] == 'send' and ls.ENTRIES['contact.start'].get('click') is True and not ls.ENTRIES['contact.start'].get('forbidden')
    for name in ('contact.free_chat', 'contact.recommend_check', 'contact.no_remind', 'contact.edit_greeting', 'contact.post_job'):
        assert ls.ENTRIES[name]['use'] == 'send' and ls.ENTRIES[name].get('forbidden') is True and not ls.ENTRIES[name].get('click'), name


def test_inject_replaces_tokens_and_rejects_unknown_names():
    assert ls.inject('document.querySelectorAll(@@chat.row@@)') == 'document.querySelectorAll(' + ls.selector('chat.row') + ')'
    with pytest.raises(KeyError): ls.inject('@@chat.nope@@')


def test_selectors_hold_no_job_or_industry_words():
    # 约束 8：定位写法里只有类名和属性，不含任何中文文字。
    for name, entry in ls.ENTRIES.items(): assert not re.search(r'[一-鿿]', entry['selector']), name


@pytest.mark.parametrize('name,page,expected', [
    ('chat.list', 'chat_list.html', 1), ('chat.row', 'chat_list.html', 4), ('chat.row_name', 'chat_list.html', 4), ('chat.row_job', 'chat_list.html', 4),
    ('chat.row_unread', 'chat_list.html', 1), ('chat.row_read', 'chat_list.html', 3), ('chat.filter', 'chat_list.html', 5),
    ('chat.header_name', 'chat_read.html', 1), ('chat.header_job', 'chat_read.html', 1), ('chat.system_job', 'chat_read.html', 1),
    ('chat.system_job', 'chat_conv_no_job.html', 0), ('chat.message', 'chat_read.html', 4), ('chat.message_out', 'chat_read.html', 2),
    ('chat.message_in', 'chat_read.html', 1), ('chat.message_text', 'chat_read.html', 3), ('chat.message_read', 'chat_read.html', 2),
    ('chat.message_readed', 'chat_read.html', 1), ('chat.editor', 'chat_read.html', 1), ('chat.send', 'chat_read.html', 1),
    ('areas.notice', 'home_notice.html', 1), ('areas.notice', 'risk_dialog.html', 1), ('areas.dialogs', 'risk_dialog.html', 2),
    ('areas.dialogs', 'home_notice.html', 0), ('privileges.outreach', 'home_notice.html', 4), ('jobs.row', 'jobs.html', 2), ('jobs.title', 'jobs.html', 2),
    # 11-30 外联演练 Task 5b：找人页、简历详情、打招呼语。
    ('search.form', 'search.html', 1), ('search.keyword', 'search.html', 1), ('search.submit', 'search.html', 1), ('search.title_box', 'search.html', 1),
    ('search.company_box', 'search.html', 1), ('search.city', 'search.html', 2), ('search.years', 'search.html', 1), ('search.education', 'search.html', 1),
    ('search.other_item', 'search.html', 4), ('search.school', 'search.html', 1), ('search.enrollment', 'search.html', 1), ('search.enrollment_value', 'search.html', 1), ('search.age', 'search.html', 1), ('search.gender', 'search.html', 1), ('search.save_condition', 'search.html', 1),
    ('search.hide_viewed', 'search.html', 1), ('search.hide_chat', 'search.html', 1), ('search.total', 'search.html', 1), ('search.card', 'search.html', 4),
    ('search.card_name', 'search.html', 4), ('search.card_button', 'search.html', 4), ('resume.root', 'resume.html', 1), ('resume.section', 'resume.html', 5),
    ('resume.actions', 'resume.html', 11), ('greeting.tab', 'greetings.html', 5), ('greeting.section', 'greetings.html', 3), ('greeting.selected', 'greetings.html', 1),
    ('greeting.by_job_item', 'greetings_by_job.html', 2), ('greeting.by_job_item', 'greetings_by_job_empty.html', 0), ('greeting.write', 'greetings_by_job.html', 4),
    # 12-01 第 3a 批 Task 2：列表标签、空状态、消息方向与发送中、永不点击项。
    ('chat.tab', 'chat_list.html', 5), ('chat.list_empty', 'chat_greeting_tab.html', 1), ('chat.list_empty', 'chat_list.html', 0), ('chat.message_body', 'chat_inbound.html', 2),
    ('chat.message_sending', 'chat_inbound.html', 0), ('chat.editor', 'chat_inbound.html', 1), ('chat.switch_job', 'chat_inbound.html', 1), ('chat.ask_phone', 'chat_inbound.html', 1),
    ('chat.ask_wechat', 'chat_inbound.html', 1), ('chat.ask_resume', 'chat_inbound.html', 1), ('chat.super_chat', 'chat_inbound.html', 1), ('chat.recommend', 'chat_inbound.html', 1), ('chat.upload', 'chat_inbound.html', 2),
])
def test_selectors_match_the_sampled_fixtures(name, page, expected):
    assert count(fixture(page), ls.selector(name)) == expected


def test_notice_area_never_covers_a_modal():
    # 公告排除只针对页面内嵌的提示条；放进弹窗里的同类提示条照常判定。
    html = '<html><body><div class="ant-modal" aria-modal="true"><div class="ant-alert ant-alert-warning" role="alert">x</div></div></body></html>'
    assert count(html, ls.selector('areas.notice')) == 0


@pytest.mark.parametrize('prefix', ['ant', 'ant-teno', 'ant-im'])
def test_contact_selectors_match_the_synthetic_dialogs(prefix):
    # 12-02 第 3b 批 Task 4：开聊弹窗、职位下拉、推荐窗的 DOM 合成自 11-28 视频，待核实（tests/liepin_dom.py）；站内见过的三种 antd 类名前缀都认。
    # 12-03：开聊弹窗按 12-02 采到的真实骨架改写；开聊按钮只认正文 .btn-bar 里的 button.btn-ok，推荐窗底部的“免费开聊”不再同时命中（原来两个都命中）。职位下拉与推荐窗仍是合成的。
    job = {'id': '12345678', 'title': '测试职位B'}
    html = fixture('resume.html').replace('<!--PROMO-->', contact_dialog(['示例一', '示例二', '示例三'], prefix=prefix) + job_dropdown([job, job], prefix) + recommend_popup(prefix=prefix))
    expected = {'contact.start': 1, 'contact.title': 2, 'contact.close': 2, 'contact.job_select': 1, 'contact.job_value': 0, 'contact.dropdown': 1, 'contact.job_list': 0, 'contact.job_option': 2, 'contact.greeting': 3,
                'contact.submit': 1, 'contact.free_chat': 2, 'contact.recommend_check': 10, 'contact.no_remind': 5, 'contact.edit_greeting': 1, 'contact.post_job': 1}
    assert {n for n in ls.ENTRIES if n.startswith('contact.')} == set(expected)
    for name, n in expected.items():assert count(html, ls.selector(name)) == n, name
    assert count(fixture('resume.html').replace('<!--PROMO-->', contact_dialog(['示例一'], job=job, prefix=prefix)), ls.selector('contact.job_value')) == 1
    # 12-20 issue #46：虚拟列表的滚动层只在展开的下拉里认、只认一个。
    assert count(fixture('resume.html').replace('<!--PROMO-->', job_dropdown([job, job], prefix, holder=True)), ls.selector('contact.job_list')) == 1
    # 详情页本身（没有弹窗时）不在开聊弹窗的禁区里，禁区只管弹窗和下拉里的东西。
    assert count(fixture('resume.html'), ls.CONTACT_FORBIDDEN) == 0


def test_dom_helper_sends_script_on_stdin_not_command_line_12_20(monkeypatch):
    # 12-20 issue #51 现场：Windows 上夹具 HTML 连同页面脚本拼进 `node -e`，超过命令行约 32767 字符上限，
    # 抛 FileNotFoundError [WinError 206]，猎聘测试整批跑不了。脚本改从 stdin 传，命令行只留 `-`；输出按 UTF-8 读。
    import subprocess
    from tests import liepin_dom
    big = '猎聘' * 20000  # 40000 字，超过 Windows 命令行上限
    seen = []
    real = subprocess.run
    def spy(argv, **kw):
        seen.append((argv, kw));return real(argv, **kw)
    monkeypatch.setattr(liepin_dom.subprocess, 'run', spy)
    assert liepin_dom.run('return V.big.length;', big=big) == len(big)
    assert liepin_dom.run('return V.big.slice(0,2);', big=big) == '猎聘'
    argv, kw = seen[0]
    assert sum(len(a) for a in argv[1:]) < 100 and big[:10] not in ' '.join(argv)
    assert kw.get('encoding') == 'utf-8' and len(kw['input']) > len(big)
