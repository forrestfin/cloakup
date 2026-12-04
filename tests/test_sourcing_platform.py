import subprocess
import sys

import pytest

from cloakup import sourcing_platform as sp, boss_access, boss_chat, boss_recommend, boss_contact, access, sourcing
from cloakup.boss_chat import ChatSelectionUnavailable


def test_boss_adapter_registered_with_legacy_keys():
    a = sp.adapter_for('boss')
    assert (a.environment_id, a.state_key, a.chat_prefix, a.candidate_prefix, a.profile_dir) == ('boss:default', 'boss', 'boss-chat:', 'boss-geek:', 'profiles/boss')
    assert a.chat is boss_chat and a.recommend is boss_recommend
    assert a.hosts == ('zhipin.com',) and a.chat_url == boss_chat.CHAT_URL and a.access is boss_access
    from cloakup import boss_adapter, boss_contact_consent, boss_jobs, boss_requests, boss_resume, boss_selectors
    assert boss_adapter.BOSS is a
    assert (a.contact, a.resume, a.requests, a.consent, a.jobs, a.selectors) == (boss_contact, boss_resume, boss_requests, boss_contact_consent, boss_jobs, boss_selectors)

def test_unregistered_platform():
    # 11-29 猎聘第 2 批 Task 9：猎聘已登记，没登记的平台换成虚构的名字测。
    assert not sp.has_adapter('nowhere')
    with pytest.raises(KeyError): sp.adapter_for('nowhere')

def test_registered_includes_boss():
    # 取代原来的 registered()==['boss']：BOSS 仍是第一个登记的平台，猎聘在它之后。
    assert sp.has_adapter('boss') and [x.platform for x in sp.registered()] == ['boss', 'liepin']

def test_error_aliases_are_same_classes():
    assert sp.ChatSelectionUnavailable is ChatSelectionUnavailable
    assert sp.SendAborted is boss_chat.SendAborted
    assert sp.ProfileChanged is boss_recommend.ProfileChanged and sp.GreetingVerificationError is boss_recommend.GreetingVerificationError
    assert sp.ObservationUnavailable is boss_contact.ObservationUnavailable
    assert sp.PlatformRiskNotice is access.PlatformRiskNotice and sp.SourcingError is sourcing.SourcingError

def test_session_without_platform_is_boss():
    assert sp.adapter_of(object()).platform == 'boss'
    assert sp.platform_of(type('S', (), {'platform': None})()) == 'boss'
    with pytest.raises(KeyError): sp.adapter_of(type('S', (), {'platform': 'nowhere'})())  # Task 9：猎聘已登记，换成没登记的平台

def test_adapter_for_url_matches_hosts():
    assert sp.adapter_for_url('https://www.zhipin.com/web/chat/index').platform == 'boss'
    assert sp.adapter_for_url('https://zhipin.com/').platform == 'boss'
    assert sp.adapter_for_url('https://evilzhipin.com/') is None
    assert sp.adapter_for_url('https://www.liepin.com/').platform == 'liepin' and sp.adapter_for_url('https://h.liepin.com/im/showmsgnewpage').platform == 'liepin'  # Task 9 起已登记
    assert sp.adapter_for_url('https://evilliepin.com/') is None and sp.adapter_for_url('') is None

@pytest.mark.parametrize('first', ['cloakup.boss_chat', 'cloakup.sourcing_platform', 'cloakup.boss_adapter', 'cloakup.access', 'cloakup.boss_access', 'cloakup.browser'])
def test_import_order_has_no_cycle(first):
    code = f"import {first}; from cloakup import sourcing_platform as sp; assert sp.adapter_for('boss').chat.__name__ == 'cloakup.boss_chat'"
    subprocess.run([sys.executable, '-c', code], check=True)


def test_main_loop_has_no_direct_boss_imports():
    from pathlib import Path
    import re
    src = Path(__file__).resolve().parent.parent.joinpath('cloakup/autopilot.py').read_text()
    assert not re.search(r'\bboss_(chat|recommend|contact|resume|requests|contact_consent|jobs|selectors)\b', src)


from tests.test_planning_dialogue import env, finish  # noqa: E402,F401  复用规划对话的场景夹具


async def test_patch_on_boss_module_reaches_main_loop(env, monkeypatch):
    # 与 tests/test_planning_dialogue.py 的已确认答案发送场景相同，只是替身直接挂在 boss_chat 模块上：主循环在调用时经适配取属性，替身照样生效。
    from cloakup import autopilot
    from cloakup.attention import AttentionStore
    from cloakup.autonomy import next_step
    m, s, c, p, t = env; m.account_execution.set_task(t['id'], [c['id']], 'running')
    todo = next(x for x in AttentionStore(m.db).reconcile([], [c]) if x['kind'] == 'question')
    async def generate(*a, **kw): return {'id': 'plan', 'reply': '已纳入确认答案'}
    m.generate_definition_plan = generate
    await s.submit(t['id'], {'reviewed': True, 'message': '结算周期', 'answer': '按月结算。'}, todo); await finish(s)
    c = m.cases.load(c['id']); p = c['candidates'][p['id']]
    snap = {'messages': [{'external_id': 'q', 'direction': 'in', 'text': '结算周期是多久？'}], 'fingerprint': 'same'}
    autopilot.revisit_question(m.cases, c, p, snap)
    sent = []
    async def read(*a, **kw): return snap
    async def send(*a, **kw): sent.append(a); return {'evidence': 'synthetic verified delivery', 'message_id': 'out', 'delivery_status': 'delivered'}
    async def checkpoint(*a): pass
    async def sleep(*a): pass
    m.checkpoint = checkpoint
    monkeypatch.setattr(boss_chat, 'read_conversation', read); monkeypatch.setattr(boss_chat, 'send_once', send); monkeypatch.setattr(autopilot.asyncio, 'sleep', sleep)
    await autopilot.dispatch_reply(m, {'account_runner': True}, object(), c, p, snap, next_step(p))
    p = m.cases.load(c['id'])['candidates'][p['id']]
    assert len(sent) == 1 and p['outbox'][-1]['status'] == 'sent' and p['outbox'][-1]['receipt']['message_id'] == 'out'


SHARED = ['decision_runtime', 'attention', 'page_health', 'page_advisor', 'greeting_policy', 'conversation_semantics',
          'followup', 'resume_closure', 'autonomy', 'job_config', 'job_sourcing', 'task_policy', 'account_execution', 'selection_recovery']

@pytest.mark.parametrize('mod', SHARED)
def test_shared_module_has_no_direct_boss_imports(mod):
    # 11-29 批 1 Task 5：共用模块只经适配取平台页面模块（含函数内的延迟导入）。
    from pathlib import Path
    import re
    src = Path(__file__).resolve().parent.parent.joinpath(f'cloakup/{mod}.py').read_text()
    assert not re.search(r'(from \.boss_\w+ import|from \. import boss_\w+|import cloakup\.boss_)', src)

@pytest.mark.parametrize('first', ['cloakup.' + m for m in SHARED])
def test_shared_module_imports_first_without_cycle(first):
    code = f"import {first}; from cloakup import sourcing_platform as sp; assert sp.adapter_for('boss').selectors.__name__ == 'cloakup.boss_selectors'"
    subprocess.run([sys.executable, '-c', code], check=True)


def test_every_registered_platform_signs_its_own_page_modules():
    # 11-29 批 1 终审：已注册页面适配的平台必须在 PLATFORM_RUNTIME_FILES 里登记自己的页面模块，否则 .get(platform,()) 会悄悄只签共用文件。
    from pathlib import Path
    from cloakup import agent_workspace as aw
    root=Path(aw.__file__).parent
    platforms=[a.platform for a in sp.registered() if sp.has_adapter(a.platform)]
    assert platforms
    for p in platforms:
        assert aw.PLATFORM_RUNTIME_FILES.get(p),p
        assert all((root/name).is_file() for name in aw.PLATFORM_RUNTIME_FILES[p]),p
    assert all((root/name).is_file() for name in aw.SHARED_RUNTIME_FILES)


# ---- 11-29 猎聘第 2 批 Task 9：注册猎聘只读适配。 ----
def test_liepin_registered_writable_with_outreach():
    from cloakup import liepin_access, liepin_adapter, liepin_chat, liepin_jobs, liepin_readonly, liepin_requests, liepin_search, liepin_selectors
    a = sp.adapter_for('liepin')
    assert a is liepin_adapter.LIEPIN
    assert (a.environment_id, a.state_key, a.chat_prefix, a.candidate_prefix, a.profile_dir, a.hosts) == ('liepin:default', 'liepin', 'liepin-chat:', 'liepin-res:', 'profiles/liepin', ('liepin.com',))
    assert a.chat_url == 'https://h.liepin.com/im/showmsgnewpage' == liepin_chat.CHAT_URL
    assert (a.chat, a.jobs, a.selectors, a.access) == (liepin_chat, liepin_jobs, liepin_selectors, liepin_access)
    # 11-30 外联演练 Task 5b：找人（recommend）换成只读的 liepin_search；12-01 第 3a 批 Task 5：资料申请换成 liepin_requests（写入口在 writes_enabled=False 时仍拒绝）；首聊、简历、交换应答仍是占位。
    assert (a.recommend, a.contact, a.resume, a.requests, a.consent) == (liepin_search.recommend, liepin_readonly.contact, liepin_readonly.resume, liepin_requests, liepin_readonly.consent)
    # 12-01 第 3a 批 Task 7：打开写入（回复、追聊、要简历）；按会话发起方准入、发出文字查联系方式；没有页面自愈。12-02 第 3b 批 Task 8：首聊开关打开。
    assert (a.label, a.writes_enabled, a.outreach_enabled, a.origin_gate, a.contact_filter, a.self_heal) == ('猎聘', True, True, True, True, False)


def test_liepin_outreach_enabled_but_first_contact_stays_manual():
    # 12-02 第 3b 批 Task 8（管理员决定）：适配层放开首聊，执行器排首聊批次；第一次“立即沟通”仍由管理员亲手点（人工阶段开关不动）：
    # 每天至多交给管理员 1 位、7 天没人处理作废。人工阶段且没有未对上的首聊记录时，读沟通列表不多读“我发起的”标签（仍是两次点击的一趟）。
    import time
    from cloakup import liepin_contact
    a = sp.adapter_for('liepin')
    assert a.writes_enabled and a.outreach_enabled and liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is False
    assert (liepin_contact.MANUAL_DAILY, liepin_contact.ADMIN_PENDING_DAYS) == (5, 7)   # 12-03 管理员：人工阶段每天最多交出 5 位
    quiet = {'id': 'c', 'platform': 'liepin', 'candidates': {'p': {'id': 'p', 'outbox': []}}}
    waiting = {'id': 'd', 'platform': 'liepin', 'candidates': {'p': {'id': 'p', 'outbox': [{'id': 'm', 'intent': 'first_contact', 'status': 'admin_pending', 'admin_pending_at': time.time()}]}}}
    assert liepin_contact.wants_initiated([quiet], a.outreach_enabled) is False and liepin_contact.wants_initiated([quiet, waiting], a.outreach_enabled) is True


def test_duplicate_register_raises():
    from cloakup.liepin_adapter import LIEPIN
    import dataclasses
    for adapter in (LIEPIN, sp.adapter_for('boss'), dataclasses.replace(LIEPIN, label='别的')):
        with pytest.raises(ValueError, match='已登记'):sp.register(adapter)
    assert sp.adapter_for('liepin') is LIEPIN and [x.platform for x in sp.registered()] == ['boss', 'liepin']


@pytest.mark.parametrize('platform', ['boss', 'liepin'])
def test_host_registry_consistent(platform):
    # 每个平台登记的 hosts 与访问检查的 host_pattern／is_url 判断一致：根域名、子域名算本平台，形似的别家域名不算。
    import re
    a = sp.adapter_for(platform)
    is_url = a.access.is_url
    for root in a.hosts:
        for host in (root, 'www.' + root, 'h.' + root):
            assert re.search(a.access.host_pattern, host) and is_url('https://' + host + '/x') and sp.adapter_for_url('https://' + host + '/').platform == platform, host
        for host in ('evil' + root, root + '.evil.com'):
            assert not re.search(a.access.host_pattern, host) and not is_url('https://' + host + '/x') and sp.adapter_for_url('https://' + host + '/') is None, host
    from cloakup.scenarios import scenario_for_platform
    assert tuple(scenario_for_platform(platform)['hosts']) == a.hosts and scenario_for_platform(platform)['page_adapter'] == platform


async def test_liepin_write_paths_raise_through_the_real_adapter(monkeypatch):
    # A2：经真适配调用仍是占位的写入类入口一律抛 PlatformWriteDisabled（什么都不做）；读取类返回空。
    # 12-01 第 3a 批 Task 7：发送（chat.send_once）与要简历（requests.execute）已是真实现，不在这里（见 test_liepin_chat／test_liepin_requests）；
    # 接收简历、接受交换、找人切职位、首聊仍是占位。12-02 第 3b 批 Task 4 fix round 1：找人详情页的开聊动作（recommend.BossRecommendContact）已有真实现
    # （liepin_contact.LiepinContact），但适配没放开首聊（outreach_enabled=False）时照旧一建就拒绝：首聊关着就建不出开聊适配。
    # 12-02 第 3b 批 Task 8：真适配已放开首聊；修正轮 1（审阅 Important 1）：但首聊还在人工阶段（上线时的状态），真适配建不出能点击的开聊对象，
    # 适配开关和首聊开关都打开才建得出来。沟通页里的首聊入口（contact）仍是占位。
    from cloakup.sourcing_platform import PlatformWriteDisabled
    a = sp.adapter_for('liepin')
    calls = [a.resume.accept_resume_request(None, {}, None, {}, {}, {}),
             a.consent.execute(None, {}, None, {}, {}, 'accept_wechat'), a.recommend.switch_job(None, 'j', 't'), a.contact._click(None, 'x'), a.contact._find(None, 'x'), a.contact._frame_value(None, 'f', 'js')]
    for call in calls:
        with pytest.raises(PlatformWriteDisabled):await call
    assert a.writes_enabled and a.outreach_enabled
    from cloakup import liepin_contact
    assert liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is False
    with pytest.raises(PlatformWriteDisabled, match='猎聘首聊仍在人工阶段，系统没有点击任何按钮'):a.recommend.BossRecommendContact(None, require_greeting_proof=False)
    monkeypatch.setattr(liepin_contact, 'LIEPIN_FIRST_CONTACT_AUTO', True)
    assert isinstance(a.recommend.BossRecommendContact(None, require_greeting_proof=False), liepin_contact.LiepinContact)
    for build in (lambda: a.contact.BossFirstContact(None), lambda: a.contact.valid_message('你好')):
        with pytest.raises(PlatformWriteDisabled):build()
    import dataclasses
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(a, outreach_enabled=False))
    with pytest.raises(PlatformWriteDisabled):a.recommend.BossRecommendContact(None, require_greeting_proof=False)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', a)
    # 12-01 第 3a 批 Task 6：可用控件读猎聘页面（liepin_requests.inspect，只读），其余键为空。
    from cloakup import liepin_requests
    async def inspect(session): return {'buttons': {'ask_resume': {'enabled': False}}, 'requests': [], 'cards': []}
    monkeypatch.setattr(liepin_requests, 'inspect', inspect)
    assert await a.resume.inspect_permissions(None) == {'requests': [], 'accepted': False, 'contact_requests': [], 'contact_accepted': [], 'cards': [], 'buttons': {'ask_resume': {'enabled': False}}, 'confirmations': {}, 'debug': []}
    assert a.requests.available({}, {}, {}) == {} and a.consent.available({}, {}, {}) == {} and a.consent.needs_sync({}, {}) is False
    assert a.resume.is_permission_text('对方想发送附件简历给您，您是否同意') is False and a.resume.reconcile_permission(None, {}, {}, {}, {}) is None
    assert await a.recommend.close_profile(None) is False  # 找人的读取类成员见 tests/test_liepin_search.py
    assert a.recommend.job_identity({'platform_job': {'platform': 'liepin', 'encrypt_id': '12345678'}}) == '12345678' and a.recommend.job_identity({}) is None


def test_new_switches_default_to_boss_behaviour():
    # 12-01 3a 设计 5.1：可写 ≠ 可首聊；BOSS 取三个新开关的默认值，行为不变。
    boss = sp.adapter_for('boss')
    assert (boss.outreach_enabled, boss.origin_gate, boss.contact_filter) == (True, False, False)


@pytest.mark.real_limits
def test_liepin_first_contact_is_automatic_12_03():
    # 12-03 管理员：“能不能别让我点”——猎聘首聊转自动，系统自己点开聊弹窗；首聊额度从第 1 级（每天 5 个、每小时 2 个）起按级别升。
    from cloakup import liepin_contact
    assert liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is True and liepin_contact.manual_hold(__import__('types').SimpleNamespace(list=lambda: [])) is None
