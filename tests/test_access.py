"""Login handoff tests: no external sites, model calls, or real messages."""
import asyncio
import copy
import time
from types import SimpleNamespace as NS
import pytest
from cloakup.access import boss_login_required,boss_access_ready,can_recover_login
from cloakup.workbench import Workbench,WebSession
from cloakup.browser import BrowserSession
from cloakup.config import BrowserConfig,PacingConfig


def observation(path='/web/user/',labels=('登录/注册',),**raw):
    return NS(url='https://www.zhipin.com'+path,title='BOSS',
              elements=[NS(label=t,tag='button',raw={}) for t in labels],raw=raw,screenshot=None)


def test_access_needs_recruiter_page_not_claimed_login():
    assert boss_login_required(observation())
    assert not boss_access_ready(observation())
    assert not boss_access_ready(observation('/web/chat/index',()))
    assert boss_access_ready(observation('/web/chat/index',('沟通','推荐牛人')))
    assert not boss_access_ready(observation('/web/chat/index',('沟通',),challenge=['captcha']))
    assert not boss_access_ready(observation('/web/chat/index',('沟通',),risk_notice='账号存在异常'))
    assert not boss_access_ready(observation('/web/geek/',('沟通',)))


@pytest.fixture
def manager(tmp_path):
    m=Workbench(tmp_path)
    yield m
    m.close()


def job():
    return {'id':'a'*32,'mode':'automation_task','status':'running','phase':'exploration',
            'events':[],'task_snapshot':{'config':{'engine':'boss_sourcing'}}}


def test_handoff_keeps_task_and_verifies_button(manager,monkeypatch):
    value=[observation()]
    async def read(session): return value[0]
    monkeypatch.setattr(manager,'access_observation',read)
    async def scenario():
        j=job();manager.jobs[j['id']]=j
        waiting=asyncio.create_task(manager.wait_for_access(j,object(),'login'))
        manager.tasks[j['id']]=waiting
        await asyncio.sleep(0)
        assert j['status']=='waiting' and j['interaction']['kind']=='browser_access'
        assert manager.busy()['id']==j['id']
        interaction=j['interaction']['id']
        with pytest.raises(ValueError,match='尚未核验'):
            await manager.action(j['id'],{'action':'answer','interaction_id':interaction,'value':'已登录'})
        with pytest.raises(ValueError,match='尚未核验'):
            await manager.action(j['id'],{'action':'check_access','interaction_id':interaction})
        assert not waiting.done() and j['status']=='waiting'
        value[0]=observation('/web/chat/index',('沟通',))
        await manager.action(j['id'],{'action':'check_access','interaction_id':interaction})
        await waiting
        assert j['status']=='running' and j['interaction'] is None
        assert [e['kind'] for e in j['events']]==['access_required','access_restored']
        assert not manager.answers and not manager.access_sessions
        manager.tasks.pop(j['id'])
        j['status']='succeeded'
    manager.call(scenario())


def test_handoff_detects_login_automatically(manager,monkeypatch):
    async def read(session):return observation('/web/chat/index',('沟通',))
    monkeypatch.setattr(manager,'access_observation',read)
    async def scenario():
        j=job();manager.jobs[j['id']]=j
        await manager.wait_for_access(j,object(),'login')
        assert j['status']=='running' and j['interaction'] is None
        assert len(manager.db.trace(j['id']))==2
        j['status']='succeeded'
    manager.call(scenario())


def test_cancel_during_login_cleans_waiters(manager,monkeypatch):
    async def read(session):return observation()
    monkeypatch.setattr(manager,'access_observation',read)
    async def scenario():
        j=job();manager.jobs[j['id']]=j
        waiting=asyncio.create_task(manager.wait_for_access(j,object(),'login'))
        manager.tasks[j['id']]=waiting
        await asyncio.sleep(0)
        await manager.action(j['id'],{'action':'cancel'})
        with pytest.raises(asyncio.CancelledError):await waiting
        assert not manager.answers and not manager.access_sessions
        assert j['interaction'] is None and j['status']=='cancelling'
        manager.tasks.pop(j['id']);j['status']='cancelled'
    manager.call(scenario())


def test_observation_restores_target_and_invalidates_auth_caches(manager,monkeypatch):
    calls=[];observations=[observation(),observation('/web/chat/index',('沟通',))]
    async def read(self,screenshot,*args,**kwargs):
        calls.append(('observe',screenshot));return observations.pop(0)
    async def navigate(self,url):calls.append(('navigate',url));return ''
    async def handoff(j,session,reason):
        assert reason=='login';calls.append(('wait',j['id']))
    monkeypatch.setattr(BrowserSession,'observe',read)
    monkeypatch.setattr(BrowserSession,'navigate',navigate)
    monkeypatch.setattr(manager,'wait_for_access',handoff)
    j=job();session=WebSession(manager,j)
    session._boss_greeting={'old':True};session._boss_recommend_detail={'old':True}
    result=manager.call(session.observe(False))
    assert boss_access_ready(result)
    assert all(not c[1] for c in calls if c[0]=='observe')
    assert ('navigate','https://www.zhipin.com/web/chat/index') in calls
    assert session._boss_greeting is None and session._boss_recommend_detail is None


def test_legacy_login_failure_recovery_is_read_only_and_versioned(manager,monkeypatch):
    t=manager.definitions.save({'config':{'name':'Test','website':'https://example.com/','scenario':'Read','goal':'Read'}})
    j={**job(),'status':'failed','error':'SourcingError: BOSS 已显示登录表单','task_id':t['id'],'task_snapshot':copy.deepcopy(t),'params':{},'phases':[{'phase':'exploration'}]}
    manager.jobs[j['id']]=j
    assert can_recover_login(j)
    assert not can_recover_login({**j,'phase':'implementation'})
    assert not can_recover_login({**j,'phases':[{'phase':'implementation'}]})
    assert not can_recover_login({**j,'error':'身份待核实'})
    restarted=[]
    async def execute(item,recipe):
        restarted.append(item['id']);item['status']='succeeded';manager.tasks.pop(item['id'],None)
    monkeypatch.setattr(manager,'execute',execute)
    async def scenario():
        await manager.action(j['id'],{'action':'recover_login'})
        await manager.tasks[j['id']]
        assert restarted==[j['id']] and j['recoveries'][0]['phase']=='exploration'
        assert j['task_snapshot']['revision']==1
    manager.call(scenario())


def test_browser_capacity_wait_retries_without_replaying_business(manager,monkeypatch):
    class CloakBrowserLicenseError(Exception):pass
    calls=[]
    class Session:
        async def start(self):
            calls.append('start')
            if calls.count('start')==1:raise CloakBrowserLicenseError('session limit reached')
        async def close(self):calls.append('close')
    async def sleep(seconds):
        assert seconds==15
        j=manager.jobs['a'*32]
        assert j['status']=='waiting' and j['interaction']['kind']=='browser_capacity'
    monkeypatch.setattr('cloakup.workbench.asyncio.sleep',sleep)
    j=job();manager.jobs[j['id']]=j
    manager.call(manager.start_browser(j,Session()))
    assert calls==['start','close','start']
    assert j['status']=='running' and j['interaction'] is None
    assert 'capacity_wait' not in j
    assert [e['kind'] for e in j['events']]==['browser_capacity','browser_ready']
    j['status']='succeeded'


def test_invalid_license_is_not_retried_as_capacity(manager,monkeypatch):
    # 授权失败只做有限次退避重试，不进入名额等待；仍失败按原错误报出。
    from cloakup.workbench import BROWSER_LICENSE_RETRIES
    class CloakBrowserLicenseError(Exception):pass
    calls=[]
    class Session:
        async def start(self):calls.append('start');raise CloakBrowserLicenseError('invalid license')
        async def close(self):calls.append('close')
    async def sleep(seconds):assert 4<=seconds<=20
    monkeypatch.setattr('cloakup.workbench.asyncio.sleep',sleep)
    j=job();manager.jobs[j['id']]=j
    with pytest.raises(CloakBrowserLicenseError):manager.call(manager.start_browser(j,Session()))
    assert calls.count('start')==1+BROWSER_LICENSE_RETRIES
    assert 'browser_capacity' not in [e['kind'] for e in j['events']] and j.get('interaction') is None
    j['status']='failed'


def test_transient_license_check_at_startup_is_retried(manager,monkeypatch):
    # 16:02 重建容器后授权校验瞬间失败，许可证有效、名额空着，恢复后正常。
    class CloakBrowserLicenseError(Exception):pass
    calls=[]
    class Session:
        async def start(self):
            calls.append('start')
            if calls.count('start')==1:raise CloakBrowserLicenseError('license validation failed')
        async def close(self):calls.append('close')
    async def sleep(seconds):pass
    monkeypatch.setattr('cloakup.workbench.asyncio.sleep',sleep)
    j=job();manager.jobs[j['id']]=j
    manager.call(manager.start_browser(j,Session()))
    assert calls==['start','close','start'] and j['status']=='running'
    j['status']='succeeded'


def test_badge_counts_are_valid_recruiter_navigation():
    assert boss_access_ready(observation('/web/chat/index',('沟通 1',)))
    assert boss_access_ready(observation('/web/chat/index',('沟通12',)))
    assert not boss_access_ready(observation('/web/chat/index',('请沟通这个职位',)))


@pytest.mark.parametrize('authenticated', [True,False])
def test_access_selects_verified_tab_only_inside_owned_context(manager,monkeypatch,authenticated):
    login=NS(url='https://www.zhipin.com/web/user/',is_closed=lambda:False)
    other=NS(url='https://www.zhipin.com/web/chat/index',is_closed=lambda:False)
    outside=NS(url='https://example.com/',is_closed=lambda:False)
    session=NS(page=login,context=NS(pages=[login,other,outside]),last_obs='original',_observed_frames={'original':True})
    calls=[]
    async def observe(self,*a,**kw):
        calls.append(self.page)
        obs=observation('/web/chat/index',('沟通 1',)) if self.page is other and authenticated else observation()
        self.last_obs=obs;self._observed_frames={'changed':True};return obs
    monkeypatch.setattr(BrowserSession,'observe',observe)
    result=manager.call(manager.access_observation(session))
    assert boss_access_ready(result)==authenticated
    if authenticated:assert session.page is other
    else:assert session.page is login and session.last_obs=='original' and session._observed_frames=={'original':True}
    assert outside not in calls


def test_legacy_reply_triggers_real_check_after_login(manager,monkeypatch):
    async def observe(session):return observation('/web/chat/index',('沟通 1',))
    monkeypatch.setattr(manager,'access_observation',observe)
    async def scenario():
        j=job();manager.jobs[j['id']]=j
        task=asyncio.create_task(manager.wait_for_access(j,object(),'login'))
        await asyncio.sleep(0)
        await manager.action(j['id'],{'action':'answer','interaction_id':j['interaction']['id'],'value':'已登录'})
        await task
        assert j['status']=='running' and j['interaction'] is None
        j['status']='succeeded'
    manager.call(scenario())


def test_boss_popup_cannot_steal_conversation_focus(manager):
    session=WebSession(manager,job())
    original=object();session.page=original
    session._on_new_page(NS(url='about:blank'))
    assert session.page is original


# ---- 11-28 第一批 D。诊断：频繁提示消失后照常继续——“操作过于频繁／环境存在异常／账号存在异常”被当成验证码，
# 等页面看着恢复就接着干。改为：风险提示出现就立即暂停任务交给管理员；验证码仍按原流程等人工完成。 ----
from cloakup.access import boss_risk_notice,boss_verification_required,PlatformRiskNotice


@pytest.mark.parametrize('notice',['操作过于频繁','环境存在异常','账号存在异常'])
def test_risk_notice_is_its_own_case_not_a_captcha(notice):
    obs=observation('/web/chat/index',('沟通',),text='提示：'+notice+'，请稍后再试',risk_notice=notice)
    assert boss_risk_notice(obs)==notice
    assert not boss_verification_required(obs) and not boss_access_ready(obs)
    captcha=observation('/web/chat/index',('沟通',),challenge=['captcha'],text='请完成安全验证')
    assert boss_verification_required(captcha) and boss_risk_notice(captcha) is None
    assert boss_risk_notice(observation('/web/chat/index',('沟通',),text='沟通 3')) is None


def _runner_job(manager):
    manager.account_execution.set_task('task',['c1'],'running',actor='admin',reason='start_or_resume')
    j={**job(),'mode':'boss_autopilot','account_runner':True,'params':{'case_ids':['c1']}}
    manager.jobs[j['id']]=j
    return j


def test_risk_notice_pauses_the_task_at_once_without_waiting_for_it_to_clear(manager,monkeypatch):
    # 11-28 诊断：频繁提示消失后照常继续。提示出现即暂停（system / platform_risk_notice），不进入等待人工校验，本次运行不再做任何页面动作。
    seen=[observation('/web/chat/index',('沟通',),text='操作过于频繁，请稍后再试',risk_notice='操作过于频繁')]
    async def read(self,screenshot,*args,**kwargs):return seen[0]
    waits=[];logs=[]
    async def handoff(j,session,reason):waits.append(reason)
    monkeypatch.setattr(BrowserSession,'observe',read)
    monkeypatch.setattr(manager,'wait_for_access',handoff)
    monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    j=_runner_job(manager);session=WebSession(manager,j)
    with pytest.raises(PlatformRiskNotice):manager.call(session.observe(False))
    assert waits==[]
    member=manager.account_execution.members()[0]
    assert member['status']=='paused' and member['history'][-1]['actor']=='system' and member['history'][-1]['reason']=='platform_risk_notice'
    assert member['platform_risk']['text']=='操作过于频繁'
    assert any(c=='state' and f.get('type')=='platform_risk_notice' and f.get('actor')=='system' and f.get('reason')=='platform_risk_notice' and f.get('notice')=='操作过于频繁' for c,f in logs)
    message=j['events'][-1]['message']
    assert '平台出现风险提示' in message and '已立即暂停' in message and '管理员' in message
    # 提示消失也不接着干：本次运行的下一个安全点和页面动作都直接停下。
    seen[0]=observation('/web/chat/index',('沟通',))
    with pytest.raises(PlatformRiskNotice):manager.call(manager.checkpoint(j))
    async def act():return 'clicked'
    with pytest.raises(PlatformRiskNotice):manager.call(session._act('click',act))
    with pytest.raises(PlatformRiskNotice):manager.call(session._tidy('clear',act))
    j['status']='failed'


def test_captcha_still_waits_for_the_human_to_finish_it(manager,monkeypatch):
    seen=[observation('/web/chat/index',('沟通',),challenge=['captcha']),observation('/web/chat/index',('沟通',))]
    async def read(self,screenshot,*args,**kwargs):return seen.pop(0)
    async def navigate(self,url):return ''
    waits=[]
    async def handoff(j,session,reason):waits.append(reason)
    monkeypatch.setattr(BrowserSession,'observe',read);monkeypatch.setattr(BrowserSession,'navigate',navigate)
    monkeypatch.setattr(manager,'wait_for_access',handoff)
    j=_runner_job(manager)
    manager.call(WebSession(manager,j).observe(False))
    assert waits==['verification'] and manager.account_execution.members()[0]['status']=='running'
    j['status']='succeeded'


def test_risk_notice_during_a_captcha_wait_stops_instead_of_resuming(manager,monkeypatch):
    seen=[observation('/web/chat/index',('沟通',),risk_notice='环境存在异常')]
    async def read(session):return seen[0]
    monkeypatch.setattr(manager,'access_observation',read)
    async def scenario():
        j=_runner_job(manager)
        with pytest.raises(PlatformRiskNotice):await manager.wait_for_access(j,object(),'verification')
        assert j['interaction'] is None and not manager.answers
        assert manager.account_execution.members()[0]['history'][-1]['reason']=='platform_risk_notice'
        j['status']='failed'
    manager.call(scenario())


# ---- 11-28 终审：风险提示的匹配用了整页文字（body innerText 加内嵌页面），候选人消息、列表摘要、简历里出现“环境存在异常”这类词
# （例如测试岗位的简历）就会整单即停、当天不首聊。只认平台提示的位置：toast、对话框、alert、notice 节点和只剩平台外壳的短页面。 ----
FAKE_DOM_JS=r'''
function desc(e){return e.children.flatMap(c=>[c,...desc(c)])}
function one(e,s){let m;
 if(m=s.match(/^\[([\w-]+)(?:(\*?=)"([^"]*)")?\]$/)){const v=e.getAttribute(m[1]);if(v==null)return false;if(!m[2])return true;return m[2]==='='?v===m[3]:v.includes(m[3]);}
 if(m=s.match(/^\.([\w-]+)$/))return (e.getAttribute('class')||'').split(/\s+/).includes(m[1]);
 if(/^[a-z]+$/.test(s))return e.tagName===s.toUpperCase();
 throw new Error('unsupported selector '+s);}
function el(tag,attrs,text,children){const e={tagName:tag.toUpperCase(),attrs:attrs||{},own:text||'',children:children||[],parent:null};
 e.children.forEach(c=>c.parent=e);e.getAttribute=n=>n in e.attrs?e.attrs[n]:null;
 Object.defineProperty(e,'innerText',{get(){return [e.own,...e.children.map(c=>c.innerText)].filter(Boolean).join('\n')}});
 e.getBoundingClientRect=()=>({width:e.attrs.hidden?0:100,height:e.attrs.hidden?0:20});
 e.matches=sel=>sel.split(',').some(s=>one(e,s.trim()));
 e.closest=sel=>{let n=e;while(n){if(n.matches(sel))return n;n=n.parent}return null};
 e.querySelectorAll=sel=>desc(e).filter(d=>d.matches(sel));e.querySelector=sel=>e.querySelectorAll(sel)[0]||null;return e;}
function run(body,top,href){const win={};win.top=top?win:{};globalThis.window=win;globalThis.location={href:href||'https://www.zhipin.com/web/chat/index'};
 globalThis.document={body,querySelectorAll:s=>body.querySelectorAll(s)};return eval(SNIPPET);}
const nav=el('div',{class:'nav'},'沟通 推荐牛人 职位管理 '.repeat(30));
const out={};
for(const p of WORDS){out[p]={
 message:run(el('body',{},'',[nav,el('div',{class:'chat-conversation'},'',[el('div',{class:'chat-message-list'},'',[el('div',{class:'message-item'},'',[el('span',{},'我们测试'+p+'的场景'),el('div',{class:'msg-notice'},p)])])])]),true),
 preview:run(el('body',{},'',[nav,el('div',{class:'user-list'},'',[el('div',{class:'geek-item','data-id':'1'},'',[el('span',{class:'push-text'},p),el('span',{class:'tip-popup'},p)])])]),true),
 resume_frame:run(el('body',{},'',[el('div',{role:'dialog'},p),el('div',{},p)]),false,'https://www.zhipin.com/web/frame/c-resume/?id=1'),
 resume_dialog:run(el('body',{},'',[nav,el('div',{class:'boss-dialog'},'',[el('div',{class:'resume-detail'},'工作经历：负责'+p+'排查')])]),true),
 page_text:run(el('body',{},'',[nav,el('div',{class:'content'},'某段文字提到'+p)]),true),
 hidden_toast:run(el('body',{},'',[nav,el('div',{class:'boss-toast',hidden:true},p)]),true),
 toast:run(el('body',{},'',[nav,el('div',{class:'boss-toast'},'您的'+p+'，请稍后再试')]),true),
 dialog:run(el('body',{},'',[nav,el('div',{role:'dialog'},'',[el('div',{class:'title'},'提示'),el('div',{},p+'，部分功能已限制')])]),true),
 frame_toast:run(el('body',{},'',[el('div',{class:'boss-toast'},p)]),false,'https://www.zhipin.com/web/frame/recommend/'),
 interstitial:run(el('body',{},'',[el('div',{},p)]),true)};}
console.log(JSON.stringify(out));
'''


def test_risk_notice_is_matched_only_on_platform_notice_surfaces():
    import json,shutil,subprocess
    from cloakup.access import RISK_NOTICE_JS,RISK_NOTICES
    node=shutil.which('node')
    if not node:pytest.skip('本机没有 node，跳过页面脚本的行为测试')
    script=FAKE_DOM_JS.replace('SNIPPET',json.dumps(RISK_NOTICE_JS)).replace('WORDS',json.dumps(RISK_NOTICES,ensure_ascii=False))
    out=json.loads(subprocess.run([node,'-e',script],capture_output=True,text=True,check=True,timeout=30).stdout)
    for p in RISK_NOTICES:
        r=out[p]
        assert r['message'] is None and r['preview'] is None and r['resume_frame'] is None and r['resume_dialog'] is None and r['page_text'] is None and r['hidden_toast'] is None,r
        assert r['toast']==p and r['dialog']==p and r['frame_toast']==p and r['interstitial']==p,r


def test_risk_notice_ignores_candidate_text_in_the_page_text_and_resume_frames():
    from cloakup.access import frame_risk_notice,RISK_NOTICE_JS
    from cloakup import page_health as ph, boss_chat as bc
    from cloakup.observe import observe_script
    for notice in ('操作过于频繁','环境存在异常','账号存在异常'):
        # 候选人消息、列表摘要、简历正文进了整页文字，但平台提示位置上没有：不算风险提示。
        obs=observation('/web/chat/index',('沟通','推荐牛人'),text='候选人：我做过'+notice+'的排查')
        assert boss_risk_notice(obs) is None and boss_access_ready(obs)
        assert frame_risk_notice('https://www.zhipin.com/web/frame/c-resume/?id=1',{'risk_notice':notice}) is None
        assert frame_risk_notice('https://www.zhipin.com/web/frame/recommend/',{'risk_notice':notice})==notice
    # 三个页面检查都用同一段只看提示位置的脚本，不再对整页文字做匹配。
    for js in (ph.HEALTH_JS,bc.RECOVERY_GUARD_JS,observe_script(10)):
        assert 'risk_notice:'+RISK_NOTICE_JS in js.replace('risk_notice: ','risk_notice:')
    assert '.match(/操作过于频繁' not in ph.HEALTH_JS.replace(RISK_NOTICE_JS,'') and '.match(/操作过于频繁' not in bc.RECOVERY_GUARD_JS.replace(RISK_NOTICE_JS,'')


def test_risk_phrase_in_page_text_but_not_in_a_notice_logs_a_suspect_and_keeps_running(manager,monkeypatch):
    # 11-28 终审复核：整页文字（含内嵌页）有风险词、提示位置识别没命中：不暂停，写 platform_risk_suspect 日志（只带命中的词），每个账号每天最多记一次。
    seen=[observation('/web/chat/index',('沟通',),text='候选人：我们组的环境存在异常时我负责排查')]
    async def read(self,screenshot,*args,**kwargs):return seen[0]
    logs=[]
    monkeypatch.setattr(BrowserSession,'observe',read)
    monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    j=_runner_job(manager);session=WebSession(manager,j)
    manager.call(session.observe(False));manager.call(session.observe(False))
    assert manager.account_execution.members()[0]['status']=='running' and not j.get('platform_risk_notice')
    suspects=[f for c,f in logs if c=='state' and f.get('type')=='platform_risk_suspect']
    assert len(suspects)==1 and suspects[0]['phrase']=='环境存在异常' and '候选人' not in str(suspects[0])
    record=manager.db.get('platform_risk_suspect','boss')
    assert record['phrase']=='环境存在异常' and '候选人' not in str(record)
    assert [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_suspect']
    j['status']='succeeded'


# ---- 11-28 第二批 D：全局页面操作预算（11-27 9 点一小时 404 次操作）。点击、输入、跳转刷新、打开会话都走 WebSession._act，各计 1 次；
# 用完后任何调用方都绕不过去。登录、验证、风险提示检查只读，不受预算限制。 ----
def _budget_world(manager,monkeypatch,job_fields=None):
    import cloakup.account_execution as ae
    monkeypatch.setattr(ae,'time',NS(time=lambda:1_800_000_000.0))
    done=[]
    async def act(self,kind,fn):
        done.append(kind)
        if kind!='navigate':return await fn()
    monkeypatch.setattr(BrowserSession,'_act',act)
    j=_runner_job(manager);j.update(job_fields or {})
    session=WebSession(manager,j);session.page=NS(url='https://www.zhipin.com/web/chat/index')
    return j,session,done


def test_every_page_action_spends_the_account_budget_and_none_can_bypass_it(manager,monkeypatch):
    from cloakup.account_execution import ActionBudgetExhausted
    j,session,done=_budget_world(manager,monkeypatch)
    async def fn():return None
    manager.call(session._act('click',fn));manager.call(session._act('type',fn));manager.call(session.navigate('https://www.zhipin.com/web/chat/index'))
    assert done==['click','type','navigate'] and manager.account_execution.action_budget()['hour_used']==3
    for _ in range(37):manager.call(session._act('click',fn))
    touched=[]
    async def blocked():touched.append(1)
    with pytest.raises(ActionBudgetExhausted):manager.call(session._act('click',blocked))
    with pytest.raises(ActionBudgetExhausted):manager.call(session.navigate('https://www.zhipin.com/web/chat/index'))
    with pytest.raises(ActionBudgetExhausted):session.spend_page_action('scroll')
    assert not touched and len(done)==40 and manager.account_execution.action_budget()['hour_used']==40
    # 删自己刚打的字照常执行并计数，不受预算拦截。
    manager.call(session._tidy('type',fn))
    assert done[-1]=='type' and manager.account_execution.action_budget()['hour_used']==41
    j['status']='succeeded'


def test_headroom_and_exempt_completion_of_a_started_platform_action(manager,monkeypatch):
    # 11-28 二批终审：多步平台写入开始前要够它需要的次数；已经开始的动作的收尾一步（申请确认）照常计数但不被预算拦，也不被 can_send 里的预算拦。
    from cloakup.account_execution import ActionBudgetExhausted
    j,session,done=_budget_world(manager,monkeypatch)
    async def fn():return None
    for _ in range(38):manager.call(session._act('click',fn))
    assert session.page_budget_headroom(2) and not session.page_budget_headroom(3)
    manager.call(session._act('click',fn));manager.call(session._act('click',fn))
    with pytest.raises(ActionBudgetExhausted):manager.call(session._act('click',fn))
    j['active_case_id']=manager.account_execution.members()[0]['case_ids'][0]
    manager.call(session.act_exempt('click',fn))
    assert done[-1]=='click' and manager.account_execution.action_budget()['hour_used']==41 and not session._budget_exempt
    assert not manager.account_execution.can_send(j['active_case_id']) and manager.account_execution.can_send(j['active_case_id'],budget=False)
    j['status']='succeeded'


def test_isolated_test_page_and_login_job_are_not_blocked_by_the_budget(manager,monkeypatch):
    # 环境快速测试跑在隔离合成页（data:），不占账号预算；管理员手动登录的任务是停止类处理，不被预算拦。
    j,session,done=_budget_world(manager,monkeypatch)
    async def fn():return None
    for _ in range(40):manager.call(session._act('click',fn))
    session.page=NS(url='data:text/html,test')
    manager.call(session._act('type',fn))
    assert manager.account_execution.action_budget()['hour_used']==40
    login=WebSession(manager,{**job(),'id':'b'*32,'mode':'login'});login.page=NS(url='https://www.zhipin.com/')
    manager.jobs[login.job['id']]=login.job
    manager.call(login._act('navigate',fn))
    assert done[-1]=='navigate'
    j['status']='succeeded';login.job['status']='succeeded'


def test_login_resume_and_risk_checks_are_never_blocked_by_the_budget(manager,monkeypatch):
    # 预算用完不能让人看不到风险：风险提示照样立即暂停任务；登录完成后回到原页面也照常进行。
    from cloakup.account_execution import ActionBudgetExhausted
    j,session,done=_budget_world(manager,monkeypatch)
    async def fn():return None
    for _ in range(40):manager.call(session._act('click',fn))
    with pytest.raises(ActionBudgetExhausted):manager.call(session._act('click',fn))
    seen=[observation(),observation('/web/chat/index',('沟通',))]
    async def read(self,screenshot,*args,**kwargs):return seen.pop(0)
    async def handoff(j,session,reason):pass
    monkeypatch.setattr(BrowserSession,'observe',read);monkeypatch.setattr(manager,'wait_for_access',handoff)
    obs=manager.call(session.observe(False))
    assert boss_access_ready(obs) and done[-1]=='navigate'
    seen[:]=[observation('/web/chat/index',('沟通',),text='操作过于频繁',risk_notice='操作过于频繁')]
    with pytest.raises(PlatformRiskNotice):manager.call(session.observe(False))
    assert manager.account_execution.members()[0]['status']=='paused'
    j['status']='failed'


# ---- 11-28 另一套环境 15:46 一闪而过的 toast“不要使用外挂插件工具”（反自动化工具的硬风控）未被识别：
# 即停名单只有“操作过于频繁／环境存在异常／账号存在异常”。同类硬风控提示一律即停、交给管理员。 ----
from cloakup.access import RISK_NOTICES


@pytest.mark.parametrize('text,word',[('不要使用外挂插件工具','外挂'),('检测到您在使用第三方工具','第三方工具'),('账号存在违规操作','违规'),
                                      ('您的账号已被封禁','封禁'),('该功能已被限制使用','限制使用'),('请勿使用插件工具','插件工具')])
def test_hard_risk_warnings_stop_the_task(text,word):
    assert word in RISK_NOTICES
    obs=observation('/web/chat/index',('沟通',),text=text,risk_notice=word)
    assert boss_risk_notice(obs)==word and not boss_access_ready(obs)


def test_hard_risk_words_are_matched_by_the_surface_script():
    from cloakup.access import RISK_NOTICE_JS
    for word in ('外挂','插件工具','第三方工具','违规','封禁','限制使用'):assert word in RISK_NOTICE_JS


# ---- 11-28 外挂警告加固 B：风险词分两级。硬风控（反自动化类：外挂、插件工具、第三方工具、违规、封禁、限制使用）与一般风控（频繁、环境异常、账号异常）。 ----
def test_hard_risk_words_are_a_subset_and_have_their_own_level():
    from cloakup.access import HARD_RISK_NOTICES,risk_level
    assert HARD_RISK_NOTICES==('外挂','插件工具','第三方工具','违规','封禁','限制使用') and set(HARD_RISK_NOTICES)<=set(RISK_NOTICES)
    assert all(risk_level(w)=='hard' for w in HARD_RISK_NOTICES)
    assert [risk_level(w) for w in ('操作过于频繁','环境存在异常','账号存在异常','异常访问行为')]==['general']*4


# ---- 11-28 外挂警告加固 A：另一套环境 15:46 的 toast“不要使用外挂插件工具”只停留两三秒，落在两次页面检查之间没被看到。
# 在隔离环境里挂只读记录器（MutationObserver，不改页面、不进页面主环境），只记新出现在平台提示位置上的风险词和时间（最多 20 条）；
# 每次风险检查（observe、HEALTH_JS、RECOVERY_GUARD_JS 都内嵌 RISK_NOTICE_JS）顺带取出，有命中就按看到风险提示处理。 ----
RECORDER_DOM_JS=FAKE_DOM_JS[:FAKE_DOM_JS.index('function run(')]+r'''
function wire(e){e.nodeType=1;Object.defineProperty(e,'parentElement',{get(){return e.parent}});Object.defineProperty(e,'textContent',{get(){return e.innerText}});
 Object.defineProperty(e,'isConnected',{get(){let n=e;while(n.parent)n=n.parent;return n.tagName==='BODY'}});e.children.forEach(wire);return e;}
const observers=[];let NOW=1e12;Date.now=()=>NOW;
globalThis.MutationObserver=class{constructor(cb){this.cb=cb;this.live=true;observers.push(this)}observe(target,opts){this.target=target;this.opts=opts}disconnect(){this.live=false}};
function page(top,href){const body=wire(el('body',{},'',[el('div',{class:'nav'},'沟通 推荐牛人 职位管理 '.repeat(30))]));
 const win={};win.top=top===false?{}:win;return {win,body,href:href||'https://www.zhipin.com/web/chat/index'};}
function enter(p){globalThis.window=p.win;globalThis.location={href:p.href,hostname:new URL(p.href).hostname};
 globalThis.document={body:p.body,documentElement:p.body,querySelectorAll:s=>p.body.querySelectorAll(s)};}
function check(p){enter(p);return eval(FLASH);}
function notice(p){enter(p);return eval(NOTICE);}
function fire(p,records){for(const o of observers)if(o.page===p&&o.live)o.cb(records);}
function add(p,node){wire(node);node.parent=p.body;p.body.children.push(node);fire(p,[{type:'childList',addedNodes:[node]}]);return node;}
function remove(p,node){p.body.children.splice(p.body.children.indexOf(node),1);node.parent=null;}
function fresh(top,href){const p=page(top,href);const before=observers.length;const first=check(p);observers.slice(before).forEach(o=>o.page=p);return [p,first,observers.length-before];}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
(async()=>{const out={};
 for(const w of WORDS){
  let [p,first,installed]=fresh();const r={first,installed};
  const t=add(p,el('div',{class:'boss-toast'},'不要'+w+'，请注意'));remove(p,t);
  r.surface_after=notice(p);r.flash=check(p);r.drained=check(p);
  add(p,el('div',{class:'chat-conversation'},'',[el('div',{class:'chat-message-list'},'',[el('div',{class:'msg-notice'},w)])]));
  add(p,el('div',{class:'content'},'某段文字提到'+w));
  r.candidate=check(p);
  const box=add(p,el('div',{role:'dialog'},''));box.own='提示：'+w;fire(p,[{type:'characterData',target:{nodeType:3,parentElement:box}}]);remove(p,box);
  r.text_change=check(p);
  const late=el('div',{class:'boss-toast',hidden:true},w);add(p,late);setTimeout(()=>{late.attrs.hidden=false},100);await sleep(600);remove(p,late);
  r.late_visible=check(p);
  const ghost=el('div',{class:'boss-toast',hidden:true},w);add(p,ghost);await sleep(600);
  r.never_visible=check(p);
  // 早已在页面上的隐藏 toast，靠改 class/style 显示出来：属性变化也记。
  ghost.attrs.hidden=false;fire(p,[{type:'attributes',attributeName:'class',target:ghost}]);remove(p,ghost);
  r.attribute_shown=check(p);
  const n0=observers.length;check(p);r.reinstalled=observers.length-n0;
  out[w]=r;}
 let [p]=fresh();
 for(let i=0;i<30;i++){const t=add(p,el('div',{class:'boss-toast'},i%2?'操作过于频繁':'环境存在异常'));remove(p,t);}
 out.cap=window.__cloakupRiskRec.buf.length;out.keys=Object.keys(window.__cloakupRiskRec.buf[0]).sort();check(p);
 for(const w of ['操作过于频繁','外挂','环境存在异常']){const t=add(p,el('div',{class:'boss-toast'},w));remove(p,t);}
 out.hard_first=check(p);
 // 当场检查：一个提示里先一般后硬、或两个提示一般在前，都报硬风控。
 const both=add(p,el('div',{class:'boss-toast'},'账号存在异常，涉嫌使用外挂'));out.hard_in_one=notice(p);remove(p,both);
 const g=add(p,el('div',{class:'boss-toast'},'操作过于频繁'));const h=add(p,el('div',{role:'dialog'},'已被封禁'));out.hard_across=notice(p);remove(p,g);remove(p,h);check(p);
 // 10 分钟没人取：自行断开；下次检查在同一环境里重新挂一个新的（旧的已断开），没断开时不重复挂。
 [p]=fresh();const mine=observers.filter(o=>o.page===p);NOW+=11*60*1000;
 const t2=add(p,el('div',{class:'boss-toast'},'外挂'));remove(p,t2);
 out.self_disconnected=mine.every(o=>!o.live);const k0=observers.length;out.after_idle=check(p);out.reinstalled_after_idle=observers.length-k0;
 observers.slice(k0).forEach(o=>o.page=p);
 const t3=add(p,el('div',{class:'boss-toast'},'外挂'));remove(p,t3);out.works_again=check(p);
 const [,,frame_installed]=fresh(false,'https://www.zhipin.com/web/frame/c-resume/?id=1');out.resume_frame_installed=frame_installed;
 const [,,plain]=fresh(false,'https://www.zhipin.com/web/frame/recommend/');out.frame_installed=plain;
 const [,,other]=fresh(true,'https://example.com/');out.other_site_installed=other;
 console.log(JSON.stringify(out));})();
'''


def _recorder_run(words):
    import json,shutil,subprocess
    from cloakup.access import RISK_NOTICE_JS,RISK_FLASH_JS
    node=shutil.which('node')
    if not node:pytest.skip('本机没有 node，跳过页面脚本的行为测试')
    script=RECORDER_DOM_JS.replace('FLASH',json.dumps(RISK_FLASH_JS)).replace('NOTICE',json.dumps(RISK_NOTICE_JS)).replace('WORDS',json.dumps(words,ensure_ascii=False))
    return json.loads(subprocess.run([node,'-e',script],capture_output=True,text=True,check=True,timeout=30).stdout)


def test_flash_toast_recorder_catches_a_warning_that_is_gone_before_the_next_check():
    words=['外挂','插件工具','操作过于频繁','环境存在异常']
    out=_recorder_run(words)
    for w in words:
        r=out[w]
        # 第一次检查挂上记录器（只挂一次）；提示出现又消失后，当场检查看不到，取记录器时取出这个词，取完就清空。
        assert r['first'] is None and r['installed']==1 and r['reinstalled']==0,r
        assert r['surface_after'] is None and r['flash']==w and r['drained'] is None,r
        # 候选人区域、整页普通文字不记；对话框文字变化、刚出现时还没显示出来的 toast、靠属性变化显示出来的 toast 都记；一直不显示的不记。
        assert r['candidate'] is None and r['text_change']==w and r['late_visible']==w and r['never_visible'] is None and r['attribute_shown']==w,r
    # 最多 20 条、只存词和时间；同时有一般和硬风控时报硬风控（记录器与当场检查都是）。
    assert out['cap']==20 and out['keys']==['at','word']
    assert out['hard_first']=='外挂' and out['hard_in_one']=='外挂' and out['hard_across']=='封禁'
    # 简历、详情类内嵌页和非 BOSS 页面不挂；其他 BOSS 内嵌页照常挂。
    assert out['resume_frame_installed']==0 and out['frame_installed']==1 and out['other_site_installed']==0


def test_flash_toast_recorder_disconnects_itself_when_nobody_drains_it():
    # Fix round 1：CloakBrowser 换了隔离环境（SPA 换路由、读超时后重建）后，旧环境里的观察器没人取也不会断开，会越积越多。
    # 10 分钟没被取过就自行断开；下次检查重新挂一个。
    out=_recorder_run([])
    assert out['self_disconnected'] and out['after_idle'] is None and out['reinstalled_after_idle']==1 and out['works_again']=='外挂'


def test_flash_toast_recorder_is_read_only_and_in_every_risk_check():
    from cloakup.access import RISK_FLASH_JS,RISK_RECORDER_JS,RISK_NOTICE_JS
    from cloakup import page_health as ph, boss_chat as bc
    from cloakup.observe import observe_script
    for word in ('click(','scrollTop=','scrollIntoView','dispatchEvent','focus(','.value=','innerHTML=','textContent=','appendChild','insertBefore','setAttribute','createElement','location.href=','reload(','fetch(','postMessage'):
        assert word not in RISK_FLASH_JS and word not in RISK_RECORDER_JS,word
    assert '__cloakupRiskRec' in RISK_RECORDER_JS and 'MutationObserver' in RISK_RECORDER_JS and 'MutationObserver' not in RISK_NOTICE_JS
    # 当场看到的提示（risk_notice）与记录器取出的（risk_flash）分开返回，日志能看出来源。
    for js in (ph.HEALTH_JS,bc.RECOVERY_GUARD_JS,observe_script(10)):assert RISK_NOTICE_JS in js and 'risk_flash:'+RISK_FLASH_JS in js.replace('risk_flash: ','risk_flash:')


def test_settle_installs_the_recorder_and_logs_a_failure_once(monkeypatch):
    # 页面跳转、刷新后由 _settle 只读重新挂上记录器（已挂过的直接返回）；挂不上记一次日志，照常继续（退回只在检查时看提示）。
    from cloakup.access import RISK_RECORDER_JS
    import cloakup.dom_reader as dr
    reads=[];logs=[]
    async def read_dom(page,expression,**kw):
        reads.append(expression)
        if page.broken:raise RuntimeError('isolated world unavailable')
        return True
    monkeypatch.setattr(dr,'read_dom',read_dom)
    monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    async def sleep(s):return None
    monkeypatch.setattr('cloakup.browser.asyncio.sleep',sleep)
    async def load(*a,**k):return None
    s=BrowserSession(BrowserConfig(),PacingConfig())
    s.page=NS(url='https://www.zhipin.com/web/chat/index',wait_for_load_state=load,broken=False)
    asyncio.run(s._settle(s.page.url))
    assert reads==[RISK_RECORDER_JS] and logs==[]
    # Fix round 1：只在 BOSS 页面上挂。
    s.page.url='https://example.com/';asyncio.run(s._settle(s.page.url))
    assert reads==[RISK_RECORDER_JS]
    s.page.url='https://www.zhipin.com/web/chat/index'
    s.page.broken=True
    asyncio.run(s._settle(s.page.url));asyncio.run(s._settle(s.page.url))
    fails=[f for c,f in logs if f.get('type')=='risk_recorder']
    assert len(fails)==1 and fails[0]['step']=='install_failed' and fails[0]['actor']=='system' and fails[0]['reason']=='RuntimeError'


def test_typing_limit_grows_with_the_text_12_23(monkeypatch):
    # 12-23 17:40：236 字的回复按拟人速度没打完就撞上固定 60 秒上限。时限按字数放宽，仍有上限；短文字不变。
    from cloakup import browser
    assert browser.typing_timeout('短') == 60 and browser.typing_timeout('字'*236) >= 120 and browser.typing_timeout('字'*5000) == 300
    used=[]
    async def wait_for(aw,timeout):used.append(timeout);return await aw
    monkeypatch.setattr(browser.asyncio,'wait_for',wait_for)
    async def noop(*a,**k):return None
    s=BrowserSession(BrowserConfig(),PacingConfig());s.page=NS(url='https://example.com/');s._settle=noop
    s.pacer=NS(before_action=noop,mark_action=lambda:None)
    s.element=lambda index:(NS(fill=noop),NS(label='输入框'))
    asyncio.run(s.type_text(1,'字'*236));asyncio.run(s.type_text(1,'短'));asyncio.run(s._act('click',noop))
    assert used==[browser.typing_timeout('字'*236),60,45]


# ---- 11-28 外挂警告加固 Fix round 1 ----
def test_flash_hit_in_observe_stops_and_logs_its_source(manager,monkeypatch):
    # 记录器取出的词放在单独的 risk_flash 字段，停机日志写明来源（flash）；同一次检查里有一般和硬风控时报硬风控。
    seen=[observation('/web/chat/index',('沟通',),risk_notice='操作过于频繁',risk_flash='外挂')]
    async def read(self,screenshot,*args,**kwargs):return seen[0]
    logs=[]
    monkeypatch.setattr(BrowserSession,'observe',read)
    monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    j=_runner_job(manager);session=WebSession(manager,j)
    with pytest.raises(PlatformRiskNotice):manager.call(session.observe(False))
    member=manager.account_execution.members()[0]
    assert member['platform_risk']['text']=='外挂' and member['platform_risk']['level']=='hard' and member['platform_risk']['source']=='flash'
    assert any(f.get('type')=='platform_risk_notice' and f.get('step')=='paused' and f.get('source')=='flash' and f.get('notice')=='外挂' for c,f in logs)
    j['status']='failed'


@pytest.mark.parametrize('mode',['login','browser_open'])
def test_flash_hit_seen_by_an_admin_login_session_is_recorded_without_halting_it(manager,monkeypatch,mode):
    # Fix round 1：登录、打开浏览器的观察也会取出记录器缓冲；原来取出后不处理就丢了。现在交给 platform_risk_stop 记下（有运行中任务则暂停、出待办），
    # 但管理员自己的登录／打开浏览器会话照常进行。
    seen=[observation('/web/chat/index',('沟通',),risk_flash='插件工具')]
    async def read(self,screenshot,*args,**kwargs):return seen[0]
    monkeypatch.setattr(BrowserSession,'observe',read)
    manager.account_execution.set_task('task',['c1'],'paused',actor='admin',reason='manual')
    j={**job(),'mode':mode,'params':{}};manager.jobs[j['id']]=j
    session=WebSession(manager,j)
    monkeypatch.setattr(session,'is_boss_task',lambda:True)
    manager.call(session.observe(False))
    assert not j.get('platform_risk_notice')
    member=manager.account_execution.members()[0]
    assert member['status']=='paused' and member['platform_risk']['text']=='插件工具' and member['platform_risk']['idle'] and member['platform_risk']['level']=='hard'
    assert [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice' and t['status']=='pending']
    j['status']='succeeded'


def test_navigation_drains_the_recorder_first_and_stops_without_spending_budget(manager,monkeypatch):
    # Fix round 1：CloakBrowser 在跳转（含 SPA 换路由）时丢掉旧隔离环境，记录器里没取的词跟着丢。跳转、刷新、点菜单离开前先只读取一次（不计预算），有命中即停。
    j,session,done=_budget_world(manager,monkeypatch)
    flashes=[None,'外挂'];reads=[]
    async def flash(self):reads.append(1);return flashes.pop(0)
    monkeypatch.setattr(BrowserSession,'read_risk_flash',flash)
    async def fn():return None
    manager.call(session._act('click',fn))
    assert reads==[] and done==['click']  # 普通点击不额外读
    manager.call(session.navigate('https://www.zhipin.com/web/chat/index'))
    assert reads==[1] and done==['click','navigate']
    with pytest.raises(PlatformRiskNotice):manager.call(session.navigate('https://www.zhipin.com/web/chat/recommend'))
    assert done==['click','navigate'] and manager.account_execution.action_budget()['hour_used']==2
    member=manager.account_execution.members()[0]
    assert member['history'][-1]['reason']=='platform_risk_notice' and member['platform_risk']['source']=='flash'
    j['status']='failed'


def test_menu_entry_clicks_drain_the_recorder_before_clicking(monkeypatch):
    from cloakup import page_health as ph, page_advisor as pa
    calls=[]
    async def targets(session,kind,labels=None):return [{'x':10,'y':10,'hit':True,'label':'消息'}]
    async def sleep(s):return None
    monkeypatch.setattr(ph,'_menu_targets',targets);monkeypatch.setattr(ph.asyncio,'sleep',sleep);monkeypatch.setattr(pa.asyncio,'sleep',sleep)
    async def gate():calls.append('drain');raise PlatformRiskNotice('外挂')
    async def act(kind,fn):calls.append(kind)
    async def nav(url):calls.append('navigate')
    session=NS(check_risk_flash=gate,_act=act,navigate=nav,page=NS(url='https://www.zhipin.com/web/chat/recommend'))
    with pytest.raises(PlatformRiskNotice):asyncio.run(pa._click_menu(session,'chat','消息'))
    assert calls==['drain']
    async def settle(session,kind):return {'healthy':True,'needs_admin':False,'has_draft':False}
    monkeypatch.setattr(ph,'_settle',settle)
    with pytest.raises(PlatformRiskNotice):asyncio.run(ph._menu_entry(session,'chat'))
    assert calls==['drain','navigate','drain']


def test_read_risk_flash_has_an_overall_time_cap(monkeypatch):
    # 11-28 外挂警告加固 Fix round 2：跳转前的取出要在总时限内结束，慢的隔离环境（主页面预热最多 12 秒、每个内嵌页 5 秒）不能吃掉跳转的超时。
    import time as _time
    import cloakup.browser as br
    import cloakup.dom_reader as dr
    monkeypatch.setattr(br,'RISK_FLASH_BUDGET',0.3)
    async def slow(*a,**k):await asyncio.sleep(5)
    monkeypatch.setattr(dr,'read_dom',slow)
    frames=[NS(url='https://www.zhipin.com/web/frame/recommend/',_impl_obj=i) for i in range(3)]
    page=NS(url='https://www.zhipin.com/web/chat/index',main_frame=object(),frames=frames,_stealth_world=NS(_human=NS(worlds=NS(evaluate=slow))))
    s=BrowserSession(BrowserConfig(),PacingConfig());s.page=page
    started=_time.monotonic()
    assert asyncio.run(s.read_risk_flash()) is None and _time.monotonic()-started<1.5


def test_recorder_skips_non_matching_nodes_before_reading_inner_text():
    # Fix round 2：观察器在 BOSS 页面的每次变动上都跑；先用 textContent 快速判断有没有风险词，没有就不读 innerText、不算布局。
    from cloakup.access import RISK_RECORDER
    look=RISK_RECORDER[RISK_RECORDER.index('const look='):RISK_RECORDER.index('const surfaces=')]
    assert look.index('textContent')<look.index('vis(e)')<look.index('innerText')


def test_hard_risk_cooldown_ends_at_the_start_of_the_fourth_local_day():
    # 11-28 警告后降强度：硬风控后冷静 3 个自然日。提示出现在 D 日（上海时间）：D 日余下时间到 D+3 日 24 点都不启动，D+4 日 0 点起才可恢复。
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from cloakup.access import HARD_RISK_COOLDOWN_DAYS,risk_cooldown_until,cooldown_end,cooldown_text
    tz=ZoneInfo('Asia/Shanghai');at=datetime(2026,11,28,20,30,tzinfo=tz).timestamp();end=datetime(2026,12,2,0,0,tzinfo=tz).timestamp()
    assert HARD_RISK_COOLDOWN_DAYS==3
    assert risk_cooldown_until({'text':'外挂','at':at,'level':'hard'})==end
    assert risk_cooldown_until({'text':'外挂','at':datetime(2026,11,28,0,0,1,tzinfo=tz).timestamp()})==end  # 旧记录没有 level，按提示词判断
    assert risk_cooldown_until({'text':'操作过于频繁','at':at,'level':'general'}) is None and risk_cooldown_until(None) is None
    # 一般风控后来被硬风控升级：从升级那一刻起算。
    assert risk_cooldown_until({'text':'操作过于频繁','at':at-5*86400,'level':'hard','upgraded_at':at})==end
    members=[{'id':'a','platform_risk':{'text':'封禁','at':at,'level':'hard'}},{'id':'b'}]
    def db(members,account=None):
        def get(kind,key):
            if account is None:raise FileNotFoundError(key)
            return account
        return NS(list=lambda kind:members,get=get)
    assert cooldown_end(db(members),end-1)==end and cooldown_end(db(members),end) is None and cooldown_end(db([{'id':'b'}]),at) is None
    # Fix round 1：账号级记录（任务全部停止时也有）同样算，取最晚的。
    assert cooldown_end(db([{'id':'b'}],{'id':'boss','text':'外挂','at':at+86400,'level':'hard'}),end)==end+86400
    text=cooldown_text(end)
    assert '12月1日' in text and '12月2日' in text and '人工' in text and 'BOSS' in text


@pytest.mark.real_limits
def test_non_runner_boss_actions_wait_for_the_window_ceiling_even_without_a_schedule(manager,monkeypatch):
    # 11-28 警告后降强度 Fix round 1（真实上限）：单次 BOSS 运行（读推荐等）没有时段设置时，页面动作原来不看执行时段；现在上限外只等、不执行。
    # 管理员登录会话和隔离合成测试页不受这道闸影响。
    from cloakup import task_policy as tp
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]})
    done=[]
    async def act(self,kind,fn):done.append(kind)
    monkeypatch.setattr(BrowserSession,'_act',act)
    class Waited(Exception):pass
    async def sleep(seconds):raise Waited()
    monkeypatch.setattr('cloakup.workbench.asyncio.sleep',sleep)
    async def fn():return None
    j={**job(),'id':'c'*32,'mode':'boss_recommend','params':{}};manager.jobs[j['id']]=j
    session=WebSession(manager,j);session.page=NS(url='https://www.zhipin.com/web/chat/recommend')
    with pytest.raises(Waited):manager.call(session._act('click',fn))
    assert not done and j['autopilot_stage']=='outside_window'
    session.page=NS(url='data:text/html,test');manager.call(session._act('click',fn));assert done==['click']
    login=WebSession(manager,{**job(),'id':'d'*32,'mode':'login'});login.page=NS(url='https://www.zhipin.com/');manager.jobs[login.job['id']]=login.job
    manager.call(login._act('navigate',fn));assert done==['click','navigate']
    j['status']='failed';login.job['status']='failed'


def test_login_recovery_is_refused_during_the_hard_risk_cooldown(manager,monkeypatch):
    # 11-29 Fix round 2（I1b）：按登录恢复（recover_login）把旧运行直接放回队列，不经过 create 里的账号级闸：冷静期内也能让旧运行重新去操作 BOSS。
    # 冷静期内拒绝（platform_risk_cooldown），运行记录保持原样、不排队。
    from cloakup.access import note_hard_risk
    from cloakup.agent_workspace import StartBlocked
    c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1');manager.cases.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'})
    t=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[c['id']]}})
    j={**job(),'status':'failed','error':'SourcingError: BOSS 已显示登录表单','task_id':t['id'],'task_snapshot':copy.deepcopy(t),'params':{'explore_only':True},'phases':[{'phase':'exploration'}]}
    manager.jobs[j['id']]=j
    restarted=[]
    async def execute(item,recipe):restarted.append(item['id']);item['status']='succeeded';manager.tasks.pop(item['id'],None)
    monkeypatch.setattr(manager,'execute',execute)
    assert can_recover_login(j)
    note_hard_risk(manager.account_execution.db,'外挂')
    async def scenario():
        with pytest.raises(StartBlocked) as caught:await manager.action(j['id'],{'action':'recover_login'})
        assert caught.value.code=='platform_risk_cooldown' and '冷静期' in str(caught.value)
        assert j['status']=='failed' and not j.get('recoveries') and j['id'] not in manager.tasks and not restarted
        manager.account_execution.db.put('platform_risk_cooldown','boss',{'id':'boss','text':'外挂','at':1,'level':'hard'})
        await manager.action(j['id'],{'action':'recover_login'});await manager.tasks[j['id']]
        assert restarted==[j['id']]
    manager.call(scenario())


def test_non_runner_boss_actions_stop_during_the_hard_risk_cooldown(manager,monkeypatch):
    # 11-29 Fix round 2（I1d）：非执行器运行的页面动作只看执行时段：运行途中来了硬风控（冷静期开始），后面的点击、跳转照样做。
    # 冷静期内直接拒绝这次页面动作；管理员登录会话和隔离合成测试页不受影响。
    from cloakup.access import note_hard_risk
    from cloakup.sourcing import SourcingError
    done=[]
    async def act(self,kind,fn):done.append(kind)
    monkeypatch.setattr(BrowserSession,'_act',act)
    async def fn():return None
    j={**job(),'id':'c'*32,'mode':'boss_recommend','params':{}};manager.jobs[j['id']]=j
    session=WebSession(manager,j);session.page=NS(url='https://www.zhipin.com/web/chat/recommend')
    manager.call(session._act('click',fn));assert done==['click']
    note_hard_risk(manager.account_execution.db,'外挂')
    with pytest.raises(SourcingError,match='冷静期'):manager.call(session._act('click',fn))
    assert done==['click']
    session.page=NS(url='data:text/html,test');manager.call(session._act('click',fn));assert done==['click','click']
    login=WebSession(manager,{**job(),'id':'d'*32,'mode':'login'});login.page=NS(url='https://www.zhipin.com/');manager.jobs[login.job['id']]=login.job
    manager.call(login._act('navigate',fn));assert done==['click','click','navigate']


# 11-29 猎聘第一批 Task 3：访问与风险检测按平台取钩子；BOSS 的记录器脚本与改造前逐字相同（快照取自改造前的 access.RISK_RECORDER）。
def test_boss_recorder_script_unchanged():
    import hashlib
    from pathlib import Path
    from cloakup import access
    before=(Path(__file__).parent/'fixtures'/'risk_recorder_boss.js').read_text(encoding='utf-8')
    assert access.RISK_RECORDER==before and access.recorder_script(r'(^|\.)zhipin\.com$')==before
    # 内嵌记录器的两段页面脚本也与改造前逐字相同（改造前算出的哈希）。
    assert hashlib.sha256(access.RISK_FLASH_JS.encode()).hexdigest()=='6b6a3e8de5c8394bc09a263e71a22b21d36f8c9822728e4fd0f9d7ea0ad9cb69'
    assert hashlib.sha256(access.RISK_RECORDER_JS.encode()).hexdigest()=='5f1f73cf3fec93864dfb6d10e2d65df7d1ecc41dd3ba35119be1f1b5dbe89d27'


def test_recorder_script_uses_given_host():
    from cloakup import access
    s=access.recorder_script(r'(^|\.)liepin\.com$')
    assert 'liepin' in s and 'zhipin' not in s
    flash,install=access.risk_scripts(r'(^|\.)liepin\.com$')
    assert 'liepin' in flash and 'zhipin' not in flash and 'liepin' in install and 'zhipin' not in install
    assert access.risk_scripts(r'(^|\.)zhipin\.com$')==(access.RISK_FLASH_JS,access.RISK_RECORDER_JS)


def test_boss_access_hooks_forward():
    from cloakup import access, boss_access
    from cloakup.sourcing_platform import adapter_for
    a=adapter_for('boss').access
    assert a is boss_access and a.host_pattern==r'(^|\.)zhipin\.com$'
    assert a.login_required is access.boss_login_required and a.is_url('https://www.zhipin.com/web/chat/index')
    assert (a.is_url,a.verification_required,a.access_ready,a.risk_notice,a.risk_source,a.risk_suspect,a.can_recover_login)==(access.is_boss_url,access.boss_verification_required,access.boss_access_ready,access.boss_risk_notice,access.boss_risk_source,access.boss_risk_suspect,access.can_recover_login)
    assert not hasattr(a,'no_such_hook')


def test_recorder_follows_the_page_platform_not_the_session(monkeypatch):
    # 通用网页任务也走 _settle／read_risk_flash：按地址找适配，用该适配的地址规则生成记录器；没有适配的地址不挂。
    from cloakup import access, sourcing_platform as sp
    import cloakup.dom_reader as dr
    fake=NS(host_pattern=r'(^|\.)liepin\.com$')
    monkeypatch.setitem(sp._ADAPTERS,'liepin',sp.PlatformAdapter(platform='liepin',environment_id='liepin:default',state_key='liepin',hosts=('liepin.com',),chat_url='',chat_prefix='',candidate_prefix='',profile_dir='',chat=None,recommend=None,contact=None,resume=None,requests=None,consent=None,jobs=None,selectors=None,access=fake))
    reads=[]
    async def read_dom(page,expression,**kw):reads.append(expression);return None
    monkeypatch.setattr(dr,'read_dom',read_dom)
    s=BrowserSession(BrowserConfig(),PacingConfig())
    s.page=NS(url='https://h.liepin.com/im/',main_frame=None,frames=[])
    asyncio.run(s._install_risk_recorder());asyncio.run(s.read_risk_flash())
    flash,install=access.risk_scripts(fake.host_pattern)
    assert reads==[install,flash]
    s.page=NS(url='https://www.zhipin.com/web/chat/index',main_frame=None,frames=[])
    asyncio.run(s._install_risk_recorder());asyncio.run(s.read_risk_flash())
    assert reads[2:]==[access.RISK_RECORDER_JS,access.RISK_FLASH_JS]
    s.page=NS(url='https://example.com/',main_frame=None,frames=[])
    asyncio.run(s._install_risk_recorder());assert asyncio.run(s.read_risk_flash()) is None and len(reads)==4


def test_liepin_hard_risk_cooldown_is_kept_apart_from_boss(tmp_path,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 2：账号级冷静期记录按平台分键（platform_risk_cooldown/<platform>），成员记录只看本平台环境的任务。
    from cloakup.access import note_hard_risk,cooldown_end,COOLDOWN_KIND
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    db=Database(tmp_path);account=AccountExecution(db)
    now=time.time()
    until=note_hard_risk(db,'外挂',now,platform='liepin')
    assert db.get(COOLDOWN_KIND,'liepin')['text']=='外挂'
    assert cooldown_end(db,now,platform='liepin')==until and cooldown_end(db,now) is None and cooldown_end(db,now,platform='boss') is None
    account.set_task('lp',['case-l'],'paused',actor='system',reason='platform_risk_notice',env='liepin:default')
    member=db.get('account_task','lp');member['platform_risk']={'text':'封禁','at':now,'level':'hard'};db.put('account_task','lp',member)
    assert cooldown_end(db,now) is None
    note_hard_risk(db,'封禁',now)
    assert db.get(COOLDOWN_KIND,'boss')['text']=='封禁' and cooldown_end(db,now)


# 11-29 猎聘第 2 批 Task 6：记录器与当场检查可排除一个区域（猎聘首页常驻公告）；BOSS 不传 exclude，脚本逐字不变。
def test_boss_recorder_snapshot_unchanged():
    import hashlib
    from pathlib import Path
    from cloakup import access
    before=(Path(__file__).parent/'fixtures'/'risk_recorder_boss.js').read_text(encoding='utf-8')
    assert access.recorder_script(r'(^|\.)zhipin\.com$',exclude='')==before and access.recorder_script(r'(^|\.)zhipin\.com$')==before
    assert access.risk_notice_script()==access.RISK_NOTICE_JS==access.risk_notice_script('')
    assert hashlib.sha256(access.RISK_NOTICE_JS.encode()).hexdigest()[:16]=='dd910f4ff15e2e68'
    assert access.risk_scripts(r'(^|\.)zhipin\.com$','')==(access.RISK_FLASH_JS,access.RISK_RECORDER_JS)


def test_recorder_exclude_and_host_checks():
    import pytest
    from cloakup import access
    with pytest.raises(ValueError):access.recorder_script(r'(^|\.)liepin\.com$/')
    s=access.recorder_script(r'(^|\.)liepin\.com$',exclude='.notice-x')
    assert '".notice-x"' in s and '.notice-x' not in access.recorder_script(r'(^|\.)liepin\.com$')
    assert '".notice-x"' in access.risk_notice_script('.notice-x')
    # 按参数缓存：同样的参数拿到同一份脚本，不同 exclude 各是各的。
    a=access.risk_scripts(r'(^|\.)liepin\.com$','.notice-x')
    assert a is access.risk_scripts(r'(^|\.)liepin\.com$','.notice-x') and a!=access.risk_scripts(r'(^|\.)liepin\.com$')
    assert all('".notice-x"' in js for js in a)


def test_liepin_login_prompt_names_liepin_not_boss_12_09(manager,monkeypatch):
    # 12-09 管理员：猎聘的等待登录／校验提示写成了 BOSS（提示、事件、面板标题都写死 BOSS）。按会话所属平台写；BOSS 原文不变。
    async def read(session): return observation()
    monkeypatch.setattr(manager,'access_observation',read)
    async def scenario(session,reason):
        j=job();manager.jobs[j['id']]=j
        waiting=asyncio.create_task(manager.wait_for_access(j,session,reason))
        await asyncio.sleep(0)
        q=dict(j['interaction']);msg=j['events'][-1]['message']
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):await waiting
        return q,msg
    q,msg=asyncio.run(scenario(NS(platform='liepin'),'login'))
    assert 'BOSS' not in q['prompt']+msg and '猎聘' in q['prompt'] and q['label']=='猎聘' and msg=='等待 猎聘 登录'
    q,_=asyncio.run(scenario(NS(platform='liepin'),'verification'))
    assert 'BOSS' not in q['prompt'] and q['prompt'].startswith('猎聘')
    q,msg=asyncio.run(scenario(object(),'login'))
    assert q['prompt']=='请在操作浏览器完成 BOSS 招聘者账号登录。平台会自动检测，核验后继续当前任务。' and q['label']=='BOSS' and msg=='等待 BOSS 登录'
