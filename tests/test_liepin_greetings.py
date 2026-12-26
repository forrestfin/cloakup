"""12-26 管理员：猎聘首聊语不必按岗位来。平台一套通用首聊语，岗位单独填了才用岗位的（cloakup/liepin_greetings.py）。"""
import pytest

from cloakup import autopilot as ap, liepin_contact, liepin_greetings as LG
from cloakup.storage import Database
from test_autopilot import GREETING, _auto, _first_contacts, env_job, liepin_env  # noqa: F401


def _without_own(env):
    case = env.case();case['desired_greeting'] = '';case['job_sourcing']['greeting'] = '';env.store.save(case);return env.case()


def test_defaults_are_ready_before_anything_is_saved(tmp_path):
    db = Database(tmp_path);view = LG.common(db)
    assert view['main'].startswith('您好，看了您的履历') and len(view['alternates']) == 2 and view['updated_at'] is None
    assert LG.texts(db) == list(LG.DEFAULT) and all(1 <= len(t) <= 100 and '{{' not in t for t in LG.DEFAULT)


def test_saved_greetings_replace_the_defaults_and_are_checked(tmp_path):
    db = Database(tmp_path)
    LG.save(db, {'main': ' 您好，聊聊？ ', 'alternates': ['备用一', '', '您好，聊聊？', '备用一']})
    assert LG.texts(db) == ['您好，聊聊？', '备用一'] and LG.common(db)['updated_at']
    for bad in ({'main': ''}, {'main': None}, {'main': '好' * 101}, {'main': '想聊{{岗位名称}}'}, {'main': '您好', 'alternates': '备用'},
                {'main': '您好', 'alternates': [1]}, {'main': '您好', 'alternates': ['一', '二', '三']}, {'main': '您好', 'alternates': ['好' * 101]}):
        with pytest.raises(ValueError):LG.save(db, bad)
    assert LG.texts(db) == ['您好，聊聊？', '备用一']


def test_a_job_greeting_wins_and_boss_never_uses_the_common_ones():
    common = ['通用主句', '通用备用'];job = {'id': 'j', 'platform': 'liepin', 'job': {'label': '岗位'}, 'desired_greeting': '岗位单独的'}
    assert {ap.pick_greeting(job, f'c{i}', common) for i in range(40)} == {'岗位单独的'}
    empty = {**job, 'desired_greeting': '', 'platform_greeting_text': '以前采用过的'}
    assert {ap.pick_greeting(empty, f'c{i}', common) for i in range(40)} == set(common)
    assert ap.pick_greeting(empty, 'c1', common) == ap.pick_greeting(empty, 'c1', common)
    assert ap.pick_greeting({**empty, 'platform': 'boss'}, 'c1', common) == '以前采用过的'


async def test_a_job_without_its_own_greeting_is_contacted_with_the_common_one(liepin_env, monkeypatch):
    # 12-26 现场：三个猎聘岗位首聊语都是空的，首聊会报“任务尚未配置首聊话术”。
    env = liepin_env;_auto(monkeypatch);_without_own(env)
    assert await env.contact() == 'contacted'
    [(_, message)] = _first_contacts(env)
    assert message['text'] in LG.DEFAULT and message['status'] == 'sent'


async def test_a_common_greeting_missing_on_the_platform_uses_the_checked_one(liepin_env, monkeypatch):
    env = liepin_env;_auto(monkeypatch);_without_own(env)
    env.seen.result = {**env.seen.result, 'greeting_adopted': '平台上选中的一句'}
    assert await env.contact() == 'contacted'
    [(_, message)] = _first_contacts(env)
    assert message['sent_text'] == '平台上选中的一句' and not env.case().get('greeting_unavailable') and 'first_contact_hold' not in env.case()


async def test_changing_the_common_greetings_releases_only_jobs_that_use_them(liepin_env, monkeypatch):
    env = liepin_env;_auto(monkeypatch);_without_own(env)
    env.seen.fail[('contact_once', 'res0000')] = liepin_contact.ContactSetupMismatch('greeting')
    await ap.first_contact(env.m, env_job(), env.session, env.case())
    assert env.case()['first_contact_hold']['mismatch'] == 'greeting'
    ids = {env.case_id}
    assert liepin_contact.settle_setup_holds(env.store, ids) == 0
    LG.save(env.db, {'main': '换一句'})
    assert liepin_contact.settle_setup_holds(env.store, ids) == 1 and 'first_contact_hold' not in env.case()
    case = env.case();case['desired_greeting'] = GREETING;case['job_sourcing']['greeting'] = GREETING
    case['first_contact_hold'] = {'kind': 'contact_setup', 'mismatch': 'greeting', 'at': 1, **liepin_contact.hold_basis(case)};env.store.save(case)
    assert liepin_contact.settle_setup_holds(env.store, ids) == 0


def test_the_module_is_signed_for_liepin_only():
    from cloakup import agent_workspace as aw
    assert 'liepin_greetings.py' in aw.runtime_files('liepin') and 'liepin_greetings.py' not in aw.runtime_files('boss')


def test_the_state_and_the_save_endpoint_carry_the_common_greetings(tmp_path):
    import asyncio
    from types import SimpleNamespace as NS
    from cloakup.workbench import Workbench, platform_state
    db = Database(tmp_path);assert platform_state(db)['liepin']['common_greetings']['main'] == LG.DEFAULT[0]
    asyncio.run(Workbench.set_common_greetings(NS(db=db), {'main': '您好', 'alternates': ['', '']}))
    flags = platform_state(db);assert flags['liepin']['common_greetings']['main'] == '您好' and 'common_greetings' not in flags['boss']


def test_task_overview_shows_and_edits_the_common_greetings():
    from test_web_platform import run_js
    run_js(r"""
state.platforms.liepin.common_greetings={main:'通用<主句>',alternates:['备用一'],updated_at:null};
let html=commonGreetingsPanel();assert(html.includes('通用&lt;主句&gt;')&&html.includes('备用一')&&html.includes('默认三句')&&html.includes('data-cg-edit'),html);
ui.workspaceTask='tl';ui.workspaceTab='overview';assert(taskWorkspace().includes('common-greetings-panel'),'liepin overview');
ui.workspaceTask='tb';assert(!taskWorkspace().includes('common-greetings-panel'),'boss overview');
ui.commonGreetingEdit=true;html=commonGreetingsPanel();assert(html.includes('data-cg-save')&&html.includes('name="alt2"'),html);
globalThis.FormData=class{constructor(){}get(k){return {main:'新主句',alt1:'',alt2:'新备用'}[k];}};
for(const [type,fn] of handlers)if(type==='submit')await fn({target:{id:'common-greetings',dataset:{cgSave:'',persist:'x'}},preventDefault(){}});
await new Promise(r=>setTimeout(r,0));
const call=calls.find(c=>c[0]==='/api/first-contact-greetings/liepin');assert(call&&call[1].main==='新主句'&&call[1].alternates.length===2,JSON.stringify(calls));
assert(jobSourcingFields({greeting:'',outreach_terms:[],recommend_filters:[]},'liepin').includes('选填')&&!jobSourcingFields({greeting:'',outreach_terms:[],recommend_filters:[]},'boss').includes('选填'),'optional label');
ui.forms={'common-greetings-0':{main:'没保存的草稿'}};ui.commonGreetingEdit=false;const edit={dataset:{cgEdit:''}};
for(const [type,fn] of handlers)if(type==='click')await fn({target:{closest:q=>q.includes('[data-cg-edit]')?edit:null,dataset:{}},preventDefault(){}});
assert(ui.commonGreetingEdit===true&&!('common-greetings-0' in ui.forms),'a cancelled draft comes back');
delete state.platforms.liepin.common_greetings;assert(commonGreetingsPanel()==='','old state');
""", with_agents=True)


def test_common_greetings_follow_the_salary_rule(tmp_path):
    # 约束 10：薪酬不报数字。岗位首聊语一直有这项检查，通用首聊语漏了（12-26 审阅）。
    from cloakup.sourcing import SourcingError
    db = Database(tmp_path)
    for body in ({'main': '您好，这个职位月薪30-50K，方便聊聊吗？'}, {'main': '您好', 'alternates': ['年薪80万，聊聊？']}):
        with pytest.raises((ValueError, SourcingError)):LG.save(db, body)
    assert LG.texts(db) == list(LG.DEFAULT)


async def test_a_common_greeting_equal_to_an_unused_job_alternate_is_not_switched_off(liepin_env, monkeypatch):
    # 12-26 审阅：岗位主句清空、原备用句挪进通用首聊语，岗位上还留着同样的备用句。原来被当成岗位备用句停用，一批人全都没联系上。
    from cloakup import job_sourcing
    env = liepin_env;_auto(monkeypatch);case = _without_own(env)
    case['job_sourcing'][job_sourcing.ALTERNATES] = ['同一句'];env.store.save(case);LG.save(env.db, {'main': '同一句'})
    env.seen.fail[('contact_once', 'res0000')] = liepin_contact.ContactSetupMismatch('greeting')
    await ap.first_contact(env.m, env_job(), env.session, env.case())
    assert not env.case().get(job_sourcing.UNAVAILABLE) and env.case()['first_contact_hold']['mismatch'] == 'greeting'


def test_job_alternates_only_count_when_the_job_has_its_own_greeting():
    from cloakup.job_sourcing import is_alternate
    case = {'desired_greeting': '主句', 'job_sourcing': {'greeting_alternates': ['备用']}}
    assert is_alternate(case, '备用') and not is_alternate(case, '主句') and not is_alternate({**case, 'desired_greeting': ''}, '备用') and not is_alternate(None, '备用')


def test_rehearsal_says_the_common_greetings_come_first():
    seen = {'selected': '平台选中的', 'by_job': {}};job = {'job': {'label': 'x'}}
    assert '通用首聊语' in ap._rehearsal_greeting_hint(job, seen, LG.DEFAULT)
    assert ap._rehearsal_greeting_hint(job, None, LG.DEFAULT) == '' == ap._rehearsal_greeting_hint(job, seen)


def test_common_greetings_move_with_the_configuration(tmp_path):
    from cloakup import config_migration as M
    (tmp_path / 'a').mkdir();(tmp_path / 'b').mkdir()
    old, new = Database(tmp_path / 'a'), Database(tmp_path / 'b');LG.save(old, {'main': '改过的一句'})
    M.import_config(new, M.export_config(old), now=1.0)
    assert LG.texts(new) == ['改过的一句']
