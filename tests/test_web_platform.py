"""11-29 猎聘第 2 批 Task 9b：执行环境页按平台各一张卡片、猎聘任务标明只读接入（cloakup/web/platform.js）。
用 node 直接跑页面脚本（桩掉 app.js／agents.js／sourcing.js 里的函数）；没有 node 时跳过。"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PRELUDE = r'''
const handlers=[];const document={addEventListener(type,fn){handlers.push([type,fn]);},querySelectorAll(){return [];}};
const calls=[];const notes=[];
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function badge(text,tone='neutral'){return `<span class="badge ${tone}"><span></span>${esc(text)}</span>`;}
const active=new Set(['queued','running','pausing','paused','waiting','compiling','cancelling','closing']);
const statuses={queued:'排队中',running:'执行中',paused:'已暂停',succeeded:'已完成',failed:'未完成'};
function tag(s){return badge(statuses[s]||s);}
function pageHead(t,d,a=''){return `<header><h1>${esc(t)}</h1><p>${esc(d)}</p>${a}</header>`;}
function empty(t){return `<div class="empty">${esc(t)}</div>`;}
function icon(){return '';}
function stamp(t){return t?'T'+t:'—';}
function fullStamp(t){return t?'F'+t:'未记录';}
function notify(m){notes.push(m);}
function render(){}
function jobName(id){return state.cases.find(c=>c.id===id)?.job.label||'未关联岗位';}
async function api(path,body){calls.push([path,body]);if(path.includes('/platform-cases'))return {case_id:'c9',summary:'已建岗位',attached:true};if(path==='/api/runs')return {id:'r1'};return path.startsWith('/api/boss/jobs?')?{jobs:[],pending:[],recent:[]}:{};}
async function guarded(fn){await fn();}
function agentData(){return {releases:[],drafts:[],sessions:[],tests:[]};}
function taskParametersEditor(){return 'PUBLISH-EDITOR';}
function greetingReadinessPanel(){return 'GREETING';}
function communicationHistory(){return '';}
function auditView(){return '';}
function candidates(c){return Object.values(c.candidates||{});}
function interaction(){return '';}
const ui={view:'tasks',forms:{},selected:new Set(),pending:false};
const boss={id:'boss:default',label:'BOSS · 当前招聘账号',owner_run_id:null,browser_alive:false,browser_url:'http://127.0.0.1:6080/vnc.html',members:[{id:'tb',status:'paused',case_ids:['cb']}]};
const liepin={id:'liepin:default',label:'猎聘 · 当前招聘账号',owner_run_id:null,browser_alive:false,browser_url:'http://127.0.0.1:6080/vnc.html',members:[],budget:{hour_used:3,hour_limit:40,day_used:9,day_limit:250,navigate_used:1,navigate_limit:6,exhausted:null}};
let state={token:'tk',runs:[],cases:[{id:'cb',job:{label:'BOSS 岗位'},candidates:{}},{id:'cl',platform:'liepin',job:{label:'数据工程师'},platform_source:{encrypt_id:'11112222'},candidates:{}}],
 definitions:[{id:'tb',revision:3,config:{name:'BOSS 寻访',website:'https://www.zhipin.com/',scenario:'候选人寻访与跟进',goal:'g',engine:'boss_sourcing',case_ids:['cb']}},{id:'tl',revision:2,config:{name:'猎聘寻访',website:'https://h.liepin.com/',scenario:'候选人寻访与跟进',goal:'g',engine:'liepin_sourcing',case_ids:['cl']}}],
 platforms:{boss:{label:'BOSS',writes_enabled:true,outreach_enabled:true},liepin:{label:'猎聘',writes_enabled:false,outreach_enabled:false}},account_execution:boss,account_environments:[boss,liepin],job_overview:{tb:{jobs:[],changes:[]},tl:{jobs:[],changes:[]}},attention:[]};
function el(html,attr){const m=html.match(new RegExp('<(?:button|a)[^>]*'+attr+'[^>]*>'));if(!m)throw Error('no element '+attr);const attrs={};for(const [,k,v] of m[0].matchAll(/(data-[a-z-]+|disabled)(?:="([^"]*)")?/g))attrs[k]=v??'';
 const dataset={};for(const [k,v] of Object.entries(attrs))if(k.startsWith('data-'))dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=v;
 const node={dataset,disabled:'disabled' in attrs,closest(sel){return sel.split(',').some(s=>{const q=s.trim().match(/^\[([a-z-]+)(?:=["']?([^"'\]]*)["']?)?\]$/);return q&&q[1] in attrs&&(q[2]===undefined||attrs[q[1]]===q[2]);})?node:null;}};return node;}
async function click(node){for(const [type,fn] of handlers)if(type==='click')fn({target:node});await new Promise(r=>setTimeout(r,0));}
function assert(ok,msg){if(!ok)throw Error(msg);}
'''


def run_js(body, with_sourcing=False, with_agents=False):
    node = shutil.which('node')
    if not node:pytest.skip('node unavailable')
    source = Path('cloakup/web/platform.js').read_text()
    prelude = PRELUDE
    if with_sourcing:
        # 连同 sourcing.js 的全局点击监听一起跑（index.html 里它先于 platform.js 加载），去掉与它同名的桩。
        prelude = re.sub(r'function (candidates|communicationHistory|auditView)\(.*\n', '', prelude) + 'function rememberForms(){}\n'
        source = Path('cloakup/web/sourcing.js').read_text().replace('"use strict";', '') + source
    if with_agents:
        # 12-07：岗位页必须项面板在 agents.js；去掉与它同名的桩后一起跑。
        agents = Path('cloakup/web/agents.js').read_text()
        names = set(re.findall(r'^function ([A-Za-z_]+)\(', agents, re.M))
        prelude = '\n'.join(line for line in prelude.split('\n') if not any(line.startswith('function '+n+'(') for n in names))
        source = agents + source
    script = prelude + source + '\n;(async()=>{' + body + '\n})().catch(e=>{console.error(e.stack||e);process.exit(1);});'
    run = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr


def test_environments_page_has_one_card_per_platform_and_boss_unchanged():
    # 12-26：页面最下面多了与平台无关的“日报上传”卡片，这里只比平台部分。
    run_js(r'''
opsReportCard=()=>'';
const legacy=(()=>{const s=state.account_environments;delete state.account_environments;const h=environmentsView();state.account_environments=s;return h;})();
state.account_environments=[boss];const bossOnly=environmentsView();
state.account_environments=[boss,liepin];const both=environmentsView();
assert(bossOnly===legacy,'BOSS-only page differs from the page without account_environments');
assert(!bossOnly.includes('猎聘')&&!bossOnly.includes('data-platform-env'),'BOSS page mentions liepin');
assert(both.startsWith(bossOnly),'BOSS part changed when the liepin card was added');
const card=both.slice(bossOnly.length);
assert((card.match(/data-platform-env=/g)||[]).length===1&&card.includes('data-platform-env="liepin:default"'),'expected exactly one liepin card');
for(const t of ['猎聘 · 当前招聘账号','只读接入：只读取沟通列表、回执与额度，不发送任何消息','没有活动浏览器窗口','本小时 3 / 40','今天 9 / 250','本小时整页跳转 1 / 6','>登录<','>打开浏览器<'])assert(card.includes(t),'card misses '+t);
''')


def test_liepin_card_buttons_post_platform_runs():
    run_js(r'''
const html=environmentsView();
const login=el(html,'data-platform-run="login"');assert(!login.disabled,'login disabled');
await click(login);
assert(JSON.stringify(calls)===JSON.stringify([['/api/runs',{mode:'login',params:{platform:'liepin'}}]]),'login body '+JSON.stringify(calls));
assert(ui.view==='execution'&&ui.run==='r1','login does not open the run');
calls.length=0;await click(el(html,'data-platform-run="browser_open"'));
assert(JSON.stringify(calls)===JSON.stringify([['/api/runs',{mode:'browser_open',params:{platform:'liepin'}}]]),'browser_open body '+JSON.stringify(calls));
// 猎聘执行器在跑时两个按钮都不可用；BOSS 忙不影响猎聘按钮
liepin.owner_run_id='lr';state.runs=[{id:'lr',status:'running',mode:'liepin_autopilot',account_runner:true,environment_id:'liepin:default'}];
const busy=environmentsView();assert(el(busy,'data-platform-run="login"').disabled&&el(busy,'data-platform-run="browser_open"').disabled,'buttons enabled while liepin busy');
liepin.owner_run_id=null;state.runs=[{id:'br',status:'running',mode:'boss_autopilot',account_runner:true,environment_id:'boss:default'}];state.busy='br';
assert(!el(environmentsView(),'data-platform-run="login"').disabled,'BOSS run blocks liepin login');
''')


def test_liepin_task_marked_readonly_without_publish_or_explore():
    run_js(r'''
ui.workspaceTask=null;ui.task=null;
const list=taskList();
const rows=list.split('<tr>').slice(2);
assert(rows.find(r=>r.includes('猎聘寻访')).includes('只读接入'),'liepin row not marked');
assert(!rows.find(r=>r.includes('BOSS 寻访')).includes('只读接入'),'BOSS row marked');
ui.platformJobs={'liepin:tl':{data:{jobs:[],pending:[],recent:[]},at:Date.now()}};
ui.workspaceTask='tl';
for(const tab of ['overview','settings','strategy']){ui.workspaceTab=tab;const h=taskWorkspace();
 assert(h.includes('只读接入'),tab+' misses 只读接入');
 for(const bad of ['PUBLISH-EDITOR','agent-workspace','data-task-facts-edit','data-task-explore','data-task-settings','data-job-revalidate','data-task-schedule-publish','data-task-scoped-publish'])assert(!h.includes(bad),tab+' offers '+bad);}
ui.workspaceTab='overview';assert(taskWorkspace().includes('data-readonly-jobs="tl"'),'liepin jobs panel missing');
ui.workspaceTab='settings';ui.workspaceTask='tb';assert(taskWorkspace().includes('PUBLISH-EDITOR'),'BOSS settings lost its editor');
''')


def test_liepin_member_controls_use_its_own_environment():
    run_js(r'''
liepin.members=[{id:'tl',status:'running',case_ids:['cl']}];liepin.owner_run_id='lr';state.runs=[{id:'lr',status:'running',mode:'liepin_autopilot',account_runner:true}];
const c=taskControls(null,'tl');
assert(c.includes('data-account-task="tl"')&&c.includes('data-account-action="pause"')&&c.includes('猎聘 · 当前招聘账号'),'liepin member controls: '+c);
assert(taskControls(null,'tb').includes('BOSS · 当前招聘账号'),'BOSS member controls changed');
''')


def test_readonly_jobs_panel_creates_and_binds_cases():
    run_js(r'''
const t=state.definitions[1];
ui.platformJobs={'liepin:tl':{data:{read_at:5,jobs:[{encrypt_id:'11112222',title:'数据工程师',detail:'上海',status_text:'正在发布'},{encrypt_id:'33334444',title:'算法工程师',detail:'北京',status_text:'正在发布'}],pending:[],recent:[],quota:{read_at:6,used:2,total:10,remaining:8}},at:Date.now()}};
const h=readonlyJobsPanel(t);
assert(h.includes('剩余 8 / 共 10'),'quota missing');
assert(!h.includes('data-platform-case-create="tl" data-eid="11112222"'),'offers to build a case twice');
await click(el(h,'data-eid="33334444"'));
assert(JSON.stringify(calls[0])===JSON.stringify(['/api/tasks/tl/platform-cases',{encrypt_id:'33334444'}]),'create body '+JSON.stringify(calls));
calls.length=0;
const bind=el(h,'data-platform-bind="liepin"');bind.closest=(sel=>sel==='[data-readonly-jobs]'?{dataset:{readonlyJobs:'tl'}}:(sel==='[data-platform-bind]'?bind:null));
await click(bind);
assert(JSON.stringify(calls[0])===JSON.stringify(['/api/boss/jobs/bind',{platform:'liepin',case_id:'cl',encrypt_ids:['11112222']}]),'bind body '+JSON.stringify(calls));
calls.length=0;await click(el(h,'data-platform-refresh="liepin"'));
assert(notes.at(-1).includes('直接起一次只读操作'),'refresh notice: '+notes.at(-1));
assert(JSON.stringify(calls[0])===JSON.stringify(['/api/boss/jobs/refresh',{platform:'liepin'}]),'refresh body '+JSON.stringify(calls));
// 绑定好后：显示职位、提示启用自动化
state.cases[1].platform_job={platform:'liepin',encrypt_id:'11112222',title:'数据工程师'};
ui.platformJobs['liepin:tl'].data.pending=[{id:'p1',kind:'job_list',status:'pending',waiting:'没有在 猎聘 上执行：当前不在系统允许的执行时段'}];
assert(readonlyJobsPanel(t).includes('暂未执行：没有在 猎聘 上执行：当前不在系统允许的执行时段'),'waiting reason not shown');
const after=readonlyJobsPanel(t);assert(after.includes('待启用自动化')&&after.includes('data-autonomy-case="cl" data-enabled="true"'),'bound case not offered autonomy');
''')


def test_bind_click_only_binds_and_stays_on_the_task_page():
    # 11-29 Task 9b 审查 Important #1：绑定按钮带 data-case，sourcing.js 的全局 [data-case] 监听会跳到岗位与事实页签。
    # 这里不桩 closest，按真实属性匹配，并让 sourcing.js 与 platform.js 的全部点击监听都收到这次点击。
    run_js(r'''
const t=state.definitions[1];ui.view='tasks';ui.workspaceTask='tl';ui.workspaceTab='overview';
ui.platformJobs={'liepin:tl':{data:{read_at:5,jobs:[{encrypt_id:'11112222',title:'数据工程师',detail:'上海',status_text:'正在发布'}],pending:[],recent:[]},at:Date.now()}};
const h=readonlyJobsPanel(t);
const tag=h.match(/<button[^>]*data-platform-bind[^>]*>/)[0];
assert(!/ data-case=/.test(tag),'bind button still carries data-case: '+tag);
const bind=el(h,'data-platform-bind="liepin"');const panel={dataset:{readonlyJobs:'tl'}};const base=bind.closest;bind.closest=sel=>sel==='[data-readonly-jobs]'?panel:base(sel);
await click(bind);
assert(JSON.stringify(calls.filter(c=>c[1]))===JSON.stringify([['/api/boss/jobs/bind',{platform:'liepin',case_id:'cl',encrypt_ids:['11112222']}]]),'calls '+JSON.stringify(calls));
assert(ui.view==='tasks'&&ui.workspaceTab==='overview'&&!ui.case,'bind click navigated: '+JSON.stringify({view:ui.view,tab:ui.workspaceTab,case:ui.case}));
''', with_sourcing=True)


def test_jobs_page_new_job_can_pick_liepin_source_without_a_task():
    # 11-30 上线现场：第一个猎聘任务保存不了（任务须至少 1 个岗位，猎聘岗位原来只能在任务里建）。管理员：新增岗位要能选猎聘来源。
    # 岗位页“新增岗位”切到“来源：猎聘”：用职位列表建岗位走 /api/platform-cases（不带任务），刷新、绑定照旧；BOSS 来源仍是原来的选择器。
    run_js(r'''
state.definitions=[state.definitions[0]];state.cases[1].platform_source={encrypt_id:'11112222'};
ui.view='sourcing';ui.showBind=true;ui.bossJobs={jobs:[],pending:[],recent:[]};ui.bossJobsAt=Date.now();
let h=sourcing();
assert(h.includes('从 BOSS 选择已发布的岗位')&&h.includes('data-bind-source="liepin"'),'boss picker or source tab missing');
await click(el(h,'data-bind-source="liepin"'));assert(ui.bindSource==='liepin','source tab did not switch');
ui.platformJobs={'liepin:':{data:{read_at:5,jobs:[{encrypt_id:'11112222',title:'数据工程师',detail:'上海',status_text:'正在发布'},{encrypt_id:'33334444',title:'算法工程师',detail:'北京',status_text:'正在发布'}],pending:[],recent:[]},at:Date.now()}};
h=sourcing();
assert(h.includes('从猎聘正在发布的职位新增岗位')&&!h.includes('从 BOSS 选择已发布的岗位'),'liepin panel not shown');
assert(h.includes('数据工程师')&&h.includes('data-platform-bind="liepin"'),'existing liepin case not listed for binding');
assert(!h.includes('data-platform-case-create'),'job-page panel must not need a task');
await click(el(h,'data-platform-new-case="liepin" data-eid="33334444"'));
assert(JSON.stringify(calls.filter(c=>c[1]))===JSON.stringify([['/api/platform-cases',{platform:'liepin',encrypt_id:'33334444'}]]),'create body '+JSON.stringify(calls));
''', with_sourcing=True)


def test_liepin_task_form_points_to_the_jobs_page():
    js = Path('cloakup/web/platform.js').read_text()
    assert '先在“岗位 → 新增岗位”选来源“猎聘”' in js and '保存任务后，在任务概览里从猎聘正在发布的职位建岗位并绑定' not in js


def test_jobs_list_shows_and_filters_by_source():
    # 11-30 管理员：岗位要区分来源，BOSS 就是 BOSS 的、猎聘就是猎聘的，都从平台同步。岗位列表加“来源”列和按来源筛选；
    # 猎聘岗位不再显示成“BOSS 直聘”，显示绑定的猎聘职位（没绑定时写“尚未绑定猎聘职位”）。
    run_js(r'''
state.definitions=[state.definitions[0]];ui.view='sourcing';ui.showBind=false;
state.cases[0].job.snapshot={company:'某公司',location:'上海'};
let h=sourcing();
assert(h.includes('<th>来源</th>'),'no source column');
assert(h.includes('data-job-source="all"')&&h.includes('data-job-source="boss"')&&h.includes('data-job-source="liepin"'),'no source filter');
const rows=h.match(/<tr data-job-row[\s\S]*?<\/tr>/g);assert(rows.length===2,'rows '+rows.length);
assert(rows[0].includes('>BOSS<')&&rows[0].includes('某公司 · 上海'),'boss row: '+rows[0]);
assert(rows[1].includes('>猎聘<')&&!rows[1].includes('BOSS 直聘')&&rows[1].includes('尚未绑定猎聘职位'),'liepin row: '+rows[1]);
state.cases[1].platform_job={platform:'liepin',encrypt_id:'11112222',title:'数据工程师',city:'北京'};
assert(sourcing().includes('猎聘职位：数据工程师 · 北京'),'bound liepin job not shown');
await click(el(h,'data-job-source="liepin"'));assert(ui.jobSource==='liepin','filter not set');
h=sourcing();const only=h.match(/<tr data-job-row[\s\S]*?<\/tr>/g);
assert(only.length===1&&only[0].includes('数据工程师')&&h.includes('1 个岗位'),'filter did not apply');
''', with_sourcing=True)


def test_candidate_evidence_loads_full_audit_and_audit_page_counts_totals():
    # 11-30 工作台刷新慢：状态里每个岗位只带最近的审计（audit_total 为总数）。候选人“执行依据”按候选人取完整记录，审计页按总数计条数。
    run_js(r'''
const api0=api;let audits=0;api=async(path,body)=>{if(path.startsWith('/api/cases/cb/audit?candidate_id=p1')){audits++;return {audit:[{kind:'harness_decision',at:1,candidate_id:'p1',details:{}},{kind:'harness_decision',at:2,candidate_id:'p1',details:{}}]};}return api0(path,body);};
const c=state.cases[0];c.audit=[];c.audit_total=5000;c.candidates={p1:{id:'p1',profile:{display_name:'候选人'},status:'waiting_reply',outbox:[],history:[]}};
ui.chatTab='messages';
candidateAudit(c,c.candidates.p1);await new Promise(r=>setTimeout(r,0));
assert(audits===1&&candidateAudit(c,c.candidates.p1).length===2,'full candidate audit not loaded');
candidateAudit(c,c.candidates.p1);assert(audits===1,'refetched within 30s');
ui.view='audit';ui.auditCase='';state.cases[1].audit=[];state.cases[1].audit_total=3;
const h=auditView();assert(h.includes('5003 条记录')&&h.includes('当前展示最近一百条'),'audit count not from totals');
''', with_sourcing=True)


def test_state_polling_never_overlaps():
    js = Path('cloakup/web/app.js').read_text()
    assert 'let refreshInFlight=null;' in js and 'if(refreshInFlight){if(!force)return;' in js


REHEARSAL_DATA = r'''
const batch={kind:'outreach_rehearsal',at:1,details:{at:1700000000,record_id:'r1',budget:{actions:14,navigations:3},ended:'完成',
 searches:[{conditions:{keywords:{mode:'all',words:['数仓','建模']},titles:{words:['数据工程师'],scope:'current'},companies:{words:[]},city:'上海',years:[3,5],education:'本科',unified:true,industry:'',current_title:'',active:'近一个月'},total:2600,skipped:['unified']},{conditions:{keywords:{mode:'any',words:['数仓']},titles:{words:[]},companies:{words:[]},city:null,years:null,education:null,active:null},total:180,skipped:[]}],
 people:[{candidate_id:'x9',number:3,card_outcome:'已打开详情',screening:{outcome:'pass',items:[{id:'m1',verdict:'met',evidence:'五年数仓经验'},{id:'m2',verdict:'unclear',evidence:'资料未提及'}]},decision:'contact',reason:'经验匹配'},
  {candidate_id:'x8',number:4,card_outcome:'已打开详情',screening:{outcome:'reject',items:[{id:'m1',verdict:'unmet',evidence:'无相关经历'}]},decision:null,reason:'不符合必须项：m1'},
  {candidate_id:'x7',number:null,card_outcome:'已沟通或不可联系',screening:null,decision:null,reason:''}],
 greetings:{selected:'您好，想和您聊聊这个职位',by_job:null},greeting_note:'将用选中的通用打招呼语：您好，想和您聊聊这个职位'}};
const failedGreeting={kind:'outreach_rehearsal',at:2,details:{at:1700000100,record_id:'r2',budget:{actions:null,navigations:null},ended:'预算用完，已看 0 位',searches:[],people:[],greetings:null,greeting_note:'未能确定招呼语（整页跳转余量不够，这次没读打招呼语）'}};
'''


def test_liepin_job_page_shows_rehearsal_button_and_results():
    # 11-30 猎聘外联演练 Task 7：猎聘岗位页“演练一批”按钮与“首聊演练”区。每批：时间、预算用量、每次搜索的条件（中文标签）与结果数、
    # 每位候选人（只显示编号，不显示姓名）的卡片结论、必须项逐条结论与依据、Harness 决定与理由、招呼语原文或“未能确定招呼语”、结束原因。
    run_js(REHEARSAL_DATA + r'''
let fetched=0;const api0=api;api=async(path,body)=>{if(path==='/api/cases/cl/rehearsals'){fetched++;return {case_id:'cl',rehearsals:[failedGreeting,batch],pending:[],failed:[]};}return api0(path,body);};
const c=state.cases[1];c.job_sourcing={must_haves:[{id:'m1',text:'五年以上数据仓库经验'},{id:'m2',text:'熟悉实时计算'}]};
c.candidates={x9:{id:'x9',profile:{display_name:'王小明'},outbox:[]}};
let h=rehearsalPanel(c);assert(h.includes('首聊演练')&&h.includes('data-rehearse="cl"')&&h.includes('演练一批'),'button missing');
await new Promise(r=>setTimeout(r,0));assert(fetched===1,'not fetched');
h=rehearsalPanel(c);rehearsalPanel(c);assert(fetched===1,'refetched within cache window');
for(const s of ['T1700000000','页面操作 14 次','整页跳转 3 次','关键词（全部）：数仓 建模','职位名称（目前）：数据工程师','城市：上海','工作年限：3–5 年','学历：本科','统招：是','活跃度：近一个月','页面上没填：统招','结果 2600 人','关键词（任意）：数仓','结果 180 人',
  '候选人 3','候选人 4','已打开详情','已沟通或不可联系','五年以上数据仓库经验','符合','五年数仓经验','熟悉实时计算','看不出','资料未提及','不符合','无相关经历','联系','经验匹配','不联系','不符合必须项',
  '您好，想和您聊聊这个职位','未能确定招呼语','预算用完，已看 0 位','结束：完成'])assert(h.includes(esc(s)),'missing '+s);
assert(!h.includes('王小明')&&!h.includes('x9')&&!h.includes('x8'),'identity leaked');
assert(h.indexOf('T1700000100')<h.indexOf('T1700000000'),'newest batch first');
await click(el(h,'data-rehearse="cl"'));
assert(JSON.stringify(calls.filter(x=>x[0].includes('/rehearsal')&&x[1]))==='[["/api/platform-cases/cl/rehearsal",{}]]','post '+JSON.stringify(calls));
assert(notes.includes('已排队，执行器在安全点处理，约几分钟'),'notice '+JSON.stringify(notes));
api=async(path,body)=>path==='/api/cases/cl/rehearsals'?{case_id:'cl',rehearsals:[],pending:[{id:'e1',status:'pending',at:5,waiting:'猎聘执行器没有在运行，演练请求保持排队'}],failed:[{id:'e0',status:'failed',at:4,error:'岗位没有开启自动沟通，演练不开批'}]}:api0(path,body);
ui.rehearsals={};rehearsalPanel(c);await new Promise(r=>setTimeout(r,0));h=rehearsalPanel(c);
assert(h.includes('演练排队中')&&h.includes('猎聘执行器没有在运行')&&/data-rehearse="cl"[^>]*disabled/.test(h),'queued state '+h);
assert(h.includes('岗位没有开启自动沟通，演练不开批'),'last failure not shown');
''', with_sourcing=True)


def test_rehearsal_button_hidden_for_boss_jobs():
    run_js(r'''
let fetched=0;const api0=api;api=async(path,body)=>{if(path.includes('/rehearsals'))fetched++;return api0(path,body);};
assert(rehearsalPanel(state.cases[0])==='','boss job shows rehearsal');await new Promise(r=>setTimeout(r,0));assert(fetched===0,'boss job fetched rehearsals');
''', with_sourcing=True)
    js = Path('cloakup/web/sourcing.js').read_text()
    assert "(c.platform||'boss')!=='boss'?platformMustHaves(c)+(typeof searchPresetPanel==='function'?searchPresetPanel(c):'')+(typeof greetingAlternatesPanel==='function'?greetingAlternatesPanel(c):'')+rehearsalPanel(c):''" in js


def test_writable_liepin_task_uses_publish_flow_and_reply_only_labels():
    # 12-01 第 3a 批 Task 7 修正轮 1：服务端开关为“可写不首聊”时，猎聘任务走草案、验收与发布（执行设置用发布编辑器、岗位与事实用发布流程），
    # 各处标“只回复不首聊”、不再写“只读接入”；不提供探索；岗位区仍是猎聘职位绑定；必须项保存走验收。来源标签仍列猎聘。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:false};
state.agent_workspace={releases:[{id:'tl',validation:'legacy_unverified'}]};
globalThis.taskFactsDraft=()=>null;globalThis.taskFactsEditor=()=>'FACTS-EDITOR';globalThis.mustHavePanel=()=>'MUST-HAVES';
ui.workspaceTask=null;ui.task=null;
const rows=taskList().split('<tr>').slice(2),lp=rows.find(r=>r.includes('猎聘寻访'));
assert(lp.includes('只回复不首聊')&&!lp.includes('只读接入'),'liepin row: '+lp);
assert(!rows.find(r=>r.includes('BOSS 寻访')).includes('只回复不首聊'),'BOSS row marked');
ui.platformJobs={'liepin:tl':{data:{jobs:[],pending:[],recent:[]},at:Date.now()}};
ui.workspaceTask='tl';
ui.workspaceTab='settings';let h=taskWorkspace();assert(h.includes('PUBLISH-EDITOR')&&!h.includes('只读接入'),'settings: '+h.slice(0,400));
ui.workspaceTab='strategy';h=taskWorkspace();assert(h.includes('data-task-facts-edit')&&!h.includes('只读接入'),'strategy: '+h.slice(0,400));
ui.workspaceTab='overview';h=taskWorkspace();
assert(h.includes('只回复不首聊')&&h.includes('data-readonly-jobs="tl"')&&h.includes('data-task-settings="tl"'),'overview misses reply-only / jobs / settings');
assert(!h.includes('只读接入')&&!h.includes('data-task-explore')&&!h.includes('本批不经草案'),'overview still read-only');
assert(readonlyTask(state.definitions[1])===false&&readonlyTask(state.definitions[0])===false,'readonlyTask');
const card=environmentsView();assert(card.includes('只回复不首聊')&&!card.includes('只读接入'),'env card');
// 编辑任务配置：有发布记录、不是只读 → 进任务工作空间的执行设置（草案与验收），不进直接保存的配置编辑器。
ui.workspaceTask=null;await click(el('<button data-task-edit="tl">','data-task-edit'));
assert(ui.workspaceTask==='tl'&&ui.workspaceTab==='settings'&&!ui.task,'task edit routes to plain config editor');
// 只读开关回来时照旧只读。
state.platforms.liepin.writes_enabled=false;assert(readonlyTask(state.definitions[1])===true&&environmentsView().includes('只读接入'),'readonly fallback');
''')


def test_task_page_shows_the_liepin_outreach_level_line():
    # 12-02 猎聘第 3b 批 Task 7：猎聘任务页一行文字显示当前首聊级别与每天上限（取 /api/state 的 platforms.<平台>.outreach_level），没有控件；
    # BOSS 没有级别、旧状态没有这一项时不显示，BOSS 任务页与原来一字不差。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:false};
state.agent_workspace={releases:[{id:'tl',validation:'legacy_unverified'}]};
ui.platformJobs={'liepin:tl':{data:{jobs:[],pending:[],recent:[]},at:Date.now()}};
ui.workspaceTab='overview';
ui.workspaceTask='tl';const before=taskWorkspace();ui.workspaceTask='tb';const bossBefore=taskWorkspace();
assert(!before.includes('首聊级别')&&!bossBefore.includes('首聊级别'),'level shown without server data');
state.platforms.liepin.outreach_level={level:2,locked:false,daily:10};
ui.workspaceTask='tl';let h=taskWorkspace();
assert(h.includes('<p class="meta">首聊级别 L2 · 每天上限 10</p>'),'level line missing: '+h.slice(0,900));
assert(h.replace('<p class="meta">首聊级别 L2 · 每天上限 10</p>','')===before,'more than one line changed');
state.platforms.liepin.outreach_level={level:1,locked:true,daily:5};h=taskWorkspace();
assert(h.includes('<p class="meta">首聊级别 L1 · 每天上限 5 · 已锁定</p>'),'locked line missing');
assert(!/<(button|input|select)[^>]*outreach-level/.test(h),'level line has controls');
ui.workspaceTask='tb';assert(taskWorkspace()===bossBefore,'BOSS task page changed');
''')


def test_liepin_first_contact_phase_labels_and_task_limit_follow_the_server():
    # 12-02 猎聘第 3b 批 Task 8：服务端开关为“可写可首聊、首聊人工阶段”时，猎聘各处标“首聊人工阶段”并写明系统不点击、交给管理员亲手打招呼，
    # 不再写“只回复不首聊”；开关改自动（没有 first_contact_manual）后不再标注，新建任务的说明里也不留下半句“猎聘。”。
    # 猎聘任务的每日新联系上限可填到服务端给的最大值（级别表最高一级），说明里写明这个数；BOSS 任务的范围与说明一字不差。仍不提供探索。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:true,first_contact_manual:true,outreach_level:{level:1,locked:false,daily:5},daily_limit_max:50};
state.agent_workspace={releases:[{id:'tl',validation:'legacy_unverified'}]};
ui.platformJobs={'liepin:tl':{data:{jobs:[],pending:[],recent:[]},at:Date.now()}};
const rows=taskList().split('<tr>').slice(2),lp=rows.find(r=>r.includes('猎聘寻访')),bossRow=rows.find(r=>r.includes('BOSS 寻访'));
assert(lp.includes('首聊人工阶段')&&!lp.includes('只回复不首聊')&&!lp.includes('只读接入'),'liepin row: '+lp);
assert(!bossRow.includes('首聊人工阶段')&&!bossRow.includes('只回复不首聊'),'BOSS row marked');
ui.workspaceTab='overview';ui.workspaceTask='tl';let h=taskWorkspace();
assert(h.includes('当前招聘账号 · 首聊人工阶段')&&h.includes('交给管理员亲手打招呼')&&h.includes('首聊级别 L1 · 每天上限 5'),'overview: '+h.slice(0,900));
assert(!h.includes('只回复不首聊')&&!h.includes('不首聊；')&&!h.includes('data-task-explore'),'overview still reply-only or offers explore');
let card=environmentsView();assert(card.includes('首聊人工阶段 · ')&&!card.includes('只回复不首聊'),'env card');
assert(platformModeText('boss')===''&&platformModeBadge('boss')==='','BOSS mode text changed');
const lpFields=taskPolicyFields({engine:'liepin_sourcing'}),bossFields=taskPolicyFields({engine:'boss_sourcing'});
assert(lpFields.includes('每日新联系上限（最高50；实际按首聊级别逐步放开）<input id="shared-daily_new_limit" name="shared_daily_new_limit" type="number" min="0" max="50" value="8" required>'),'liepin limit: '+lpFields.slice(0,1800));
assert(bossFields.includes('每日新联系上限（账号每天最多8，超过按8）<input id="shared-daily_new_limit" name="shared_daily_new_limit" type="number" min="0" max="20" value="8" required>'),'BOSS limit changed');
assert(taskPolicyFields({},'liepin_sourcing')===lpFields&&taskPolicyFields({})===bossFields,'engine argument');
ui.task='new';ui.newTaskConfig={name:'',website:'',scenario:'',goal:'',engine:'liepin_sourcing',params:{},output_schema:{type:'object'},max_steps:40,plan:null,case_ids:[]};h=taskEditor();
assert(h.includes('猎聘与 BOSS 各是一个场景、一个任务。猎聘首聊在人工阶段')&&h.includes('max="50"'),'new liepin task form: '+h.slice(0,600));
// 开自动之后：不再标人工阶段；旧状态（服务端没给最大值）按原来的 20。
delete state.platforms.liepin.first_contact_manual;
assert(platformModeText('liepin')===''&&platformModeBadge('liepin')===''&&!environmentsView().includes('首聊人工阶段'),'auto phase still marked');
h=taskEditor();assert(h.includes('猎聘与 BOSS 各是一个场景、一个任务。先在')&&!h.includes('猎聘。'),'dangling sentence without a mode');
ui.task=null;ui.workspaceTask='tl';ui.workspaceTab='overview';h=taskWorkspace();assert(h.includes('由账号任务运行')&&!h.includes('首聊人工阶段'),'auto overview');
delete state.platforms.liepin.daily_limit_max;assert(taskPolicyFields({engine:'liepin_sourcing'})===bossFields,'fallback max');
''')



def test_job_page_daily_limit_follows_the_platform_maximum():
    # 12-02 猎聘第 3b 批 Task 8 修正轮 1：岗位页“执行策略”里的每日主动联系上限原来对所有平台都写“账号每天最多8”、最大 20，
    # 而猎聘岗位的配置校验收到 50。猎聘岗位按服务端 platforms.liepin.daily_limit_max 显示范围与说明；BOSS 岗位的文字与范围一字不差。
    run_js(r'''
globalThis.platformMustHaves=()=>'';globalThis.rehearsalPanel=()=>'';
const cfg={revision:1,jd:'x',plan:null,anonymous_job:null,greeting:'您好',faq:[],facts:[],filters:[],execution:{daily_new_limit:8,outreach_terms:[]}};
state.definitions=[];state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:true,first_contact_manual:true,daily_limit_max:50};
for(const c of state.cases){c.editable_config=JSON.parse(JSON.stringify(cfg));c.job.snapshot={company:'某公司',location:'上海'};}
ui.jobTab='execution';
const field=id=>new RegExp('<label>([^<]*)<input id="cfg-'+id+'-daily_new_limit" name="daily_new_limit" type="number" min="0" max="(\\d+)"');
const boss=jobDetail(state.cases[0]).match(field('cb')),lp=jobDetail(state.cases[1]).match(field('cl'));
assert(boss&&boss[1]==='每日主动联系上限（账号每天最多8，超过按8）'&&boss[2]==='20','BOSS job limit changed: '+(boss&&boss.slice(1)));
assert(lp&&lp[1]==='每日主动联系上限（最高50；实际按首聊级别逐步放开）'&&lp[2]==='50','liepin job limit: '+(lp&&lp.slice(1)));
delete state.platforms.liepin.daily_limit_max;const old=jobDetail(state.cases[1]).match(field('cl'));
assert(old&&old[1]===boss[1]&&old[2]==='20','fallback without server maximum');
''', with_sourcing=True)


def test_overview_daily_limit_form_follows_the_platform_maximum_12_02():
    # 12-02 16:00 管理员要把猎聘任务每日首聊总额改到 50：岗位总览的“每日首聊总额”表单写死 0–20（前端校验也拦 20 以上），只能直接调接口。
    # 猎聘任务按服务端 platforms.liepin.daily_limit_max；BOSS 任务的文字、范围与提交校验一字不差。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:true,daily_limit_max:50};
state.agent_workspace={releases:[],tests:[]};
const quota={limit:8,target:5,used:0,account_used:0,account_cap:5};
state.job_overview={tb:{jobs:[],changes:[],quota},tl:{jobs:[],changes:[],quota}};
const def=id=>state.definitions.find(d=>d.id===id);
const form=h=>h.match(/每日首聊总额（0–(\d+)）<input class="job-weight" id="job-limit-[a-z]+" type="number" min="0" max="(\d+)"/);
const lp=form(taskJobsPanel(def('tl'))),boss=form(taskJobsPanel(def('tb')));
assert(lp&&lp[1]==='50'&&lp[2]==='50','liepin overview limit form: '+(lp&&lp.slice(1)));
assert(boss&&boss[1]==='20'&&boss[2]==='20','BOSS overview limit form changed: '+(boss&&boss.slice(1)));
assert(jobLimitMax('tl')===50&&jobLimitMax('tb')===20,'submit check maximum');
delete state.platforms.liepin.daily_limit_max;assert(jobLimitMax('tl')===20,'fallback without server maximum');
''')


def test_task_bind_panel_lists_unattached_platform_jobs_12_06():
    # 12-06 现场：猎聘任务启用验证后发布后，“用这个职位建岗位”建好了岗位却没并入任务（definitions.save 拒绝），任务页只列本任务的岗位，找不到“绑定职位”。
    # 现在：没进任何任务的本平台岗位也列在“岗位与职位绑定”里，带绑定按钮和“还没加入本任务”的说明。
    src = (Path(__file__).resolve().parents[1] / 'cloakup' / 'web' / 'platform.js').read_text(encoding='utf-8')
    assert "c.platform===platform&&!(state.definitions||[]).some(d=>(d.config?.case_ids||[]).includes(c.id))" in src and '还没加入本任务' in src


def test_liepin_overview_matches_boss_and_add_choices_stay_on_the_platform_12_07():
    # 12-07 管理员“猎聘和 BOSS 加入岗位统一逻辑”：可写的猎聘任务概览与 BOSS 同一个“岗位与首聊额度”面板（验收并加入、权重、撤下），
    # 下面另有猎聘的“岗位与职位绑定”；“加入岗位”的下拉只列本任务平台、不属于其他任务的岗位；猎聘任务没有“从 BOSS 选择新岗位”。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:true,daily_limit_max:50};
state.cases.push({id:'cl2',platform:'liepin',job:{label:'移动终端负责人'},platform_source:{encrypt_id:'82800023'},candidates:{}},{id:'cb2',job:{label:'另一个 BOSS 岗位'},candidates:{}});
state.agent_workspace={releases:[{id:'tl',validation:'passed'},{id:'tb',validation:'passed'}],tests:[]};
globalThis.agentData=()=>state.agent_workspace;
const quota={limit:8,target:5,used:0,account_used:0,account_cap:5};
state.job_overview={tb:{jobs:[{case_id:'cb',label:'BOSS 岗位',weight:1,outreach:'active',used:0,share:5,validated:true}],changes:[],quota,validation:'passed',shared:true},
                    tl:{jobs:[{case_id:'cl',label:'数据工程师',weight:1,outreach:'active',used:0,share:5,validated:true}],changes:[],quota,validation:'passed',shared:true}};
const def=id=>state.definitions.find(d=>d.id===id);
const options=h=>[...h.matchAll(/<option value="([a-z0-9]+)">/g)].map(m=>m[1]);
const lp=taskJobsPanel(def('tl')),bs=taskJobsPanel(def('tb'));
assert(lp.includes('验收并加入')&&options(lp).join()==='cl2','liepin add choices: '+options(lp));
assert(options(bs).join()==='cb2','boss add choices: '+options(bs));
assert(!lp.includes('从 BOSS 选择新岗位')&&bs.includes('从 BOSS 选择新岗位'),'import button by platform');
assert(lp.includes('猎聘岗位与职位绑定'),'liepin helper points to the bind area');
ui.workspaceTask='tl';ui.workspaceTab='overview';globalThis.scopedCases=()=>[];globalThis.taskScheduleSummary=()=>'';globalThis.taskAccessPanel=()=>'';globalThis.selectionRecoveryPanel=()=>'';globalThis.taskControls=()=>'';
const page=taskWorkspace();
assert(page.includes('岗位与首聊额度')&&page.includes('猎聘岗位与职位绑定'),'liepin overview shows both panels');
''')


def test_job_page_must_haves_before_joining_a_task_12_07():
    # 12-07：岗位还没纳入验证后发布的任务时，必须项（含 JD 草稿）在岗位页直接核对保存（/api/cases/<id>/must-haves），不需要先加入任务。
    run_js(r'''
const c={id:'cn',platform:'liepin',job:{label:'移动终端负责人'},job_sourcing:{must_haves:[],must_have_drafts:[{id:'mh_d',text:'草稿条件',source:'jd'}]},candidates:{}};
state.cases.push(c);
const html=platformMustHaves(c);
assert(html.includes('岗位还没加入任务')&&html.includes('直接编辑')&&!html.includes('录入客户反馈'),'pre-join must-have panel');
(async()=>{await mustHaveSubmit('', 'cn', [{id:'mh_1',text:'本科及以上学历',source:'jd',note:''}], '更新必须项');
 assert(calls.some(([p,b])=>p==='/api/cases/cn/must-haves'&&b.must_haves[0].text==='本科及以上学历'),'saved through the case endpoint: '+JSON.stringify(calls));})().catch(e=>{console.error(e);process.exit(1);});
''', with_sourcing=True, with_agents=True)


def test_platform_panel_without_browser_url_shows_desk_hint():
    # 12-09 Windows 专用机不提供 VNC 画面：browser_url 为 null 时不出“打开执行浏览器”链接，改为显示桌面上哪个窗口（browser_hint）。
    run_js(r'''
const hint='专用机桌面上左侧的BOSS浏览器窗口';
Object.assign(boss,{browser_url:null,browser_hint:hint,browser_alive:true,owner_run_id:'r9'});Object.assign(liepin,{browser_url:null,browser_hint:'专用机桌面上右侧的猎聘浏览器窗口',browser_alive:true});
state.runtime_status={browser_url:null,browser_hint:hint,browser_alive:true,task_id:'r9'};
const html=[taskControls(null,'tb'),taskControls({id:'r9',account_runner:true,status:'running'},null),environmentsView()].join('\\n');
for(const bad of ['href="null"','打开执行浏览器</a>','查看执行浏览器</a>'])assert(!html.includes(bad),'still links: '+bad);
assert(html.includes(hint)&&html.includes('专用机桌面上右侧的猎聘浏览器窗口'),'missing desk hint');
state.attention=[{id:'a1',kind:'login',title:'登录失效',detail:'d',status:'pending',created_at:1,history:[]}];const todo=attentionView();assert(!todo.includes('6080')&&!todo.includes('vnc.html')&&todo.includes(hint),'login todo still links noVNC');
''')


def app_interaction_js():
    # 12-09 终审：app.js 的 interaction()（等待登录／校验面板）连同 platform.js 一起跑，换掉 PRELUDE 里的桩。
    line = next(ln for ln in Path('cloakup/web/app.js').read_text().split('\n') if ln.startswith('function interaction(job)'))
    return 'interaction=undefined;\n' + line.replace('function interaction(job)', 'interaction=function(job)', 1) + '\n'


def test_login_panels_and_todos_point_to_the_right_platform_without_vnc():
    # 12-09 终审 #1–#3：Windows 专用机没有画面（browser_url 为 null）时，“登录并恢复此任务”旁、登录／校验待办都不出 6080／vnc.html，
    # 改为该平台在专用机桌面上的窗口；猎聘的待办指向猎聘窗口，不指向 BOSS。
    run_js(app_interaction_js() + r'''
const bh='专用机桌面上左侧的BOSS浏览器窗口',lh='专用机桌面上右侧的猎聘浏览器窗口';
Object.assign(boss,{browser_url:null,browser_hint:bh});Object.assign(liepin,{browser_url:null,browser_hint:lh});
const base={id:'r1',task_id:'tb',status:'waiting',created:1,phase:'readiness',params:{},phases:[],task_snapshot:{revision:1,config:{name:'n',scenario:'s'}}};
const run=platformRun({...base,status:'failed',can_recover_login:true});
for(const h of [run])assert(!h.includes('6080')&&!h.includes('vnc.html')&&!h.includes('Docker'),'still noVNC/Docker: '+h);
assert(run.includes(bh),'missing BOSS desk hint');
state.attention=[{id:'a2',kind:'login',platform:'liepin',title:'【猎聘】需要重新登录',detail:'d',status:'pending',created_at:1,history:[]}];
let todo=attentionView();assert(todo.includes(lh)&&!todo.includes(bh),'liepin todo points to BOSS window');
// Docker：有画面时给该平台自己的链接。
Object.assign(boss,{browser_url:'http://127.0.0.1:8766/browser/boss/vnc.html'});Object.assign(liepin,{browser_url:'http://127.0.0.1:8766/browser/liepin/vnc.html'});
todo=attentionView();assert(todo.includes('/browser/liepin/vnc.html')&&!todo.includes('/browser/boss/'),'liepin todo links BOSS view');
const dock=platformRun({...base,status:'failed',can_recover_login:true});
assert(dock.includes('href="http://127.0.0.1:8766/browser/boss/vnc.html"')&&!dock.includes('6080'),'docker link not the generated one');
state.runtime='docker';state.runtime_status={browser_alive:true,task_id:'r9'};
const envs=environmentsView()+taskControls({id:'r9',status:'running'},null);assert(!envs.includes('6080')&&envs.includes('/browser/boss/vnc.html'),'environment page still links 6080');
''')


def test_task_facts_editor_prefills_system_draft_when_job_has_none_12_11():
    # 12-11 高端猎聘交付岗（Windows 机）：岗位被任务锁定、anonymous_job 为空，/api/state 已有 10 条系统草稿，
    # 任务内“编辑岗位资料”的要求框却是空的，管理员只能手工粘贴。没有生效值时用草稿预填（要求、带类型事实、岗位方向），并提示核对。
    run_js(r'''
const draft={role:'高端猎聘交付岗',requirements:['工作地点：深圳南山区','有乙方猎头从业背景，至少5年相关经验'],facts:[{kind:'work_arrangement',value:'工作地点：深圳南山区',status:'confirmed'}],dropped:2};
const task=state.definitions[1];const c={...state.cases[1],job:{label:'高端猎聘交付岗',snapshot:{requirements:'JD'}},anonymous_job:null,confirmed_facts:[],faq:[],anonymous_draft:draft,config_locked_by:{id:'tl'}};
globalThis.localStorage={getItem(){return null;}};
const html=taskFactsEditor(task,c);
assert(html.includes('工作地点：深圳南山区\n有乙方猎头从业背景，至少5年相关经验'),'draft requirements not prefilled');
assert(html.includes('work_arrangement|工作地点：深圳南山区'),'draft facts not prefilled');
assert(html.includes('系统根据 JD')&&html.includes('已去掉 2 条'),'no draft notice');
assert(html.includes('name="role" value="高端猎聘交付岗"'),'draft role not carried');
const live={...c,anonymous_job:{role:'已生效',requirements:['生效要求']},confirmed_facts:[{kind:'requirements',value:'生效事实',status:'confirmed'}]};
const h2=taskFactsEditor(task,live);
assert(h2.includes('生效要求')&&!h2.includes('有乙方猎头')&&!h2.includes('系统根据 JD')&&h2.includes('requirements|生效事实'),'draft overrode live values');
''', with_sourcing=True, with_agents=True)


def test_stale_schedule_draft_offers_rebuild_instead_of_apply_12_12():
    # 12-12 issue #4：草案基于 v2、现在生效 v4，“应用到本任务”必被拒；页面给“按当前生效版本重建并验证”，点了先保存（服务端重建）再验证。
    run_js(r'''
const d={id:'d1',task_id:'tl',revision:8,status:'draft',base_release_revision:2,base_task_revision:2,signature:'s',bundle:{config:{...state.definitions[1].config}}};
state.agent_workspace={releases:[{id:'tl',revision:4}],drafts:[d],sessions:[],tests:[]};ui.taskScheduleDrafts={tl:'d1'};
const html=taskExecutionSettings(state.definitions[1]);
assert(html.includes('data-task-draft-rebase')&&!html.includes('data-task-schedule-publish'),'stale draft must offer rebuild, not apply: '+html);
await click(el(html,'data-task-draft-rebase'));
assert(calls[0][0]==='/api/tasks/tl/agent-workspace/draft'&&calls[0][1].draft_id==='d1'&&calls[0][1].expected_revision===8,'rebuild saves the draft first');
assert(calls[1][0]==='/api/tasks/tl/agent-workspace/test'&&calls[1][1].mode==='validate','then validates');
state.agent_workspace.releases[0].revision=2;
const fresh=taskExecutionSettings(state.definitions[1]);
assert(fresh.includes('data-task-schedule-publish')&&!fresh.includes('data-task-draft-rebase'),'current draft keeps the apply button');
''', with_agents=True)


def test_handover_button_disabled_with_reason_12_12():
    run_js(r'''
ui.handoverPreviews={'liepin:default':{data:{refusals:[{code:'sending',text:'猎聘还有 2 条消息处于发送中。',count:2},{code:'resumes_pending',text:'简历没收完',count:1}],counts:{}},at:Date.now()}};
let h=environmentsView();
let btn=h.match(/<button[^>]*data-account-handover="liepin:default"[^>]*>/)[0];
assert(btn.includes('disabled'),'button should be disabled');assert(h.includes('现在不能交接：猎聘还有 2 条消息处于发送中。'),'first reason missing');
// 只有“简历没收完”时按钮可点（确认框里再勾选放弃）。
ui.handoverPreviews['liepin:default'].data.refusals=[{code:'resumes_pending',text:'简历没收完',count:1}];
btn=environmentsView().match(/<button[^>]*data-account-handover="liepin:default"[^>]*>/)[0];assert(!btn.includes('disabled'),'resumes_pending alone must not disable');
// 进行中：按钮禁用并显示步骤。
state.account_handovers={'liepin:default':{state:'preparing',step:'pausing'}};
h=environmentsView();assert(h.includes('交接进行中')&&h.match(/<button[^>]*data-account-handover="liepin:default"[^>]*>/)[0].includes('disabled'),'in-progress state');
''')


def test_handover_confirm_posts_confirm_and_abandon_flag_12_12():
    run_js(r'''
const env='liepin:default',pv={refusals:[{code:'resumes_pending',text:'简历没收完',count:3}],counts:{tasks:1,jobs:2,candidates:7,open_items:3,pending_resumes:3,counters:['a','b']}};
api=async(path,body)=>{calls.push([path,body]);return path==='/api/account-envs/'+env+'/handover'&&!body?pv:{};};ui.view='environments';
ui.handoverPreviews={[env]:{data:pv,at:Date.now()}};
await click(el(environmentsView(),'data-account-handover="liepin:default"'));
assert(ui.handoverConfirm===env,'confirm panel not opened');
let h=environmentsView();
for(const t of ['旧账号已交给他人，本机不再使用','放弃这些简历，仍然交接','将标记为已交接的候选人：7','受影响的岗位：2'])assert(h.includes(t),'misses '+t);
assert(el(h,'data-account-handover-confirm').disabled,'confirm enabled before ticking');
const change=fn=>handlers.filter(x=>x[0]==='change').forEach(([,f])=>f(fn));
change({target:{dataset:{handoverAck:env},checked:true,closest(){return null;}}});
assert(el(environmentsView(),'data-account-handover-confirm').disabled,'still needs abandon tick');
change({target:{dataset:{handoverAbandon:env},checked:true,closest(){return null;}}});
const c=el(environmentsView(),'data-account-handover-confirm');assert(!c.disabled,'confirm should be enabled');
calls.length=0;await click(c);
const post=calls.find(x=>x[0]==='/api/account-envs/'+env+'/handover'&&x[1]);
assert(post&&post[1].confirm===true&&post[1].abandon_resumes===true,'bad post '+JSON.stringify(calls));
// 没有未收完简历时没有放弃选项，abandon_resumes 为 false。
pv.refusals=[];ui.handoverConfirm=env;ui.handoverForm={[env]:{ack:true}};
h=environmentsView();assert(!h.includes('放弃这些简历'),'abandon shown without pending resumes');
calls.length=0;await click(el(h,'data-account-handover-confirm'));
assert(calls.find(x=>x[1]&&x[1].abandon_resumes===false),'abandon flag should be false');
''')


def test_waiting_login_card_offers_login_and_rollback_12_12():
    run_js(r'''
state.account_handovers={'liepin:default':{state:'waiting_login'},'boss:default':{state:'waiting_login'}};
const h=environmentsView();
assert(h.includes('登录态已存档 · 等待新账号登录'),'waiting text');
const login=el(h,'data-platform-login');assert(login,'no login button');
const lp=h.match(/<button[^>]*data-platform-run="login"[^>]*data-platform-login[^>]*>/)[0];assert(lp.includes('data-platform="liepin"'),'liepin login must reuse data-platform-run');
calls.length=0;await click(el(lp+'x','data-platform-login'));
assert(calls.some(x=>x[0]==='/api/runs'&&x[1].mode==='login'&&x[1].params.platform==='liepin'),'login should use the existing run');
calls.length=0;await click(el(h,'data-account-handover-rollback="liepin:default"'));
assert(calls.some(x=>x[0]==='/api/account-envs/liepin:default/handover/rollback'&&x[1]),'rollback post');
assert(h.includes('data-action="boss-login"'),'boss uses its existing login control');
''')


def test_boss_job_needing_rebind_offers_rebind_12_12():
    run_js(r'''
state.cases[0].needs_rebind=true;state.cases[0].platform='boss';state.cases[1].needs_rebind=true;
ui.bossJobs={jobs:[{encrypt_id:'E1',title:'BOSS 岗位',city:'上海'},{encrypt_id:'E2',title:'别的岗位'}]};ui.bossJobsAt=Date.now();
const h=environmentsView();
assert(h.includes('data-rebind-case="cb"'),'boss rebind button');
assert(h.includes('value="E1"')&&!h.includes('value="E2"'),'only same-title jobs offered');
assert(h.includes('去岗位页重新绑定')&&!h.includes('data-rebind-case="cl"'),'liepin job uses the existing bind flow');
calls.length=0;await click(el(h,'data-rebind-case="cb"'));
assert(calls.some(x=>x[0]==='/api/cases/cb/rebind'&&x[1].encrypt_id==='E1'),'rebind post '+JSON.stringify(calls));
// 同名职位不止一个：没选就不能点。
ui.bossJobs.jobs.push({encrypt_id:'E3',title:'BOSS 岗位'});
assert(el(environmentsView(),'data-rebind-case="cb"').disabled,'ambiguous needs a pick');
handlers.filter(x=>x[0]==='change').forEach(([,f])=>f({target:{dataset:{rebindSelect:'cb'},value:'E3',closest(){return null;}}}));
assert(!el(environmentsView(),'data-rebind-case="cb"').disabled,'picked');
''')


def test_handover_in_progress_greys_out_platform_actions_12_12():
    run_js(r'''
state.cases[0].needs_rebind=true;state.cases[0].platform='boss';
ui.bossJobs={jobs:[{encrypt_id:'E1',title:'BOSS 岗位'}]};ui.bossJobsAt=Date.now();
liepin.members=[{id:'tl',status:'paused',case_ids:['cl']}];
const dis=(h,attr)=>{const m=h.match(new RegExp('<(?:button|select)[^>]*'+attr+'[^>]*>'));assert(m,'missing '+attr);return m[0].includes('disabled');};
for(const st of ['preparing','archived']){
 state.account_handovers={'liepin:default':{state:st}};
 let h=environmentsView();
 assert(dis(h,'data-platform-run="login"')&&dis(h,'data-platform-run="browser_open"'),st+': liepin card buttons');
 assert(h.includes('账号交接进行中'),'hint');
 assert(dis(taskControls(null,'tl'),'data-account-task'),st+': liepin task control');
 assert(!dis(taskControls(null,'tb'),'data-account-task'),st+': boss task must stay enabled');
 state.account_handovers={'boss:default':{state:st}};
 h=environmentsView();assert(dis(h,'data-action="boss-login"')&&dis(h,'data-rebind-case="cb"')&&dis(h,'data-rebind-select="cb"'),st+': boss controls');
 assert(dis(taskControls(null,'tb'),'data-account-task'),st+': boss task control');
 assert(!dis(environmentsView(),'data-platform-run="login"'),'liepin login must stay enabled while boss hands over');
}
state.account_handovers={'liepin:default':{state:'waiting_login'},'boss:default':{state:'waiting_login'}};
const h=environmentsView();
assert(!dis(h,'data-platform-run="login"')&&!dis(h,'data-action="boss-login"')&&!dis(taskControls(null,'tl'),'data-account-task'),'enabled again in waiting_login');
assert(h.includes('查看待办'),'todo link');
// 确认时已不需要的“放弃简历”勾选不会发出去
state.account_handovers={};ui.handoverPreviews={'liepin:default':{data:{refusals:[],counts:{}},at:Date.now()}};ui.handoverConfirm='liepin:default';ui.handoverForm={'liepin:default':{ack:true,abandon:true}};
calls.length=0;await click(el(environmentsView(),'data-account-handover-confirm'));
assert(calls.find(x=>x[1]&&x[1].confirm)[1].abandon_resumes===false,'stale abandon sent');
''')


def test_boss_task_job_rows_toggle_automation_12_19():
    # 12-19 管理员：BOSS 岗位加入任务后，岗位页“执行策略”页签被隐藏（sourcing.js jobDetail 的 owner 过滤），页面上再没有启用／停用自动化的入口。
    # 任务概览“岗位与首聊额度”每个 BOSS 岗位行带开关（与岗位页同一个 data-autonomy-case，调 /api/cases/<id>/autonomy）；
    # 猎聘任务的开关仍在“岗位与职位绑定”里，这里不重复。
    run_js(r'''
state.platforms.liepin={label:'猎聘',writes_enabled:true,outreach_enabled:true,daily_limit_max:50};
state.agent_workspace={releases:[{id:'tl',validation:'passed'},{id:'tb',validation:'passed'}],tests:[]};
globalThis.agentData=()=>state.agent_workspace;
const quota={limit:8,target:5,used:0,account_used:0,account_cap:5};
state.job_overview={tb:{jobs:[{case_id:'cb',label:'BOSS 岗位',weight:1,outreach:'active',used:0,share:5,validated:true}],changes:[],quota,validation:'passed',shared:true},
                    tl:{jobs:[{case_id:'cl',label:'数据工程师',weight:1,outreach:'active',used:0,share:5,validated:true}],changes:[],quota,validation:'passed',shared:true}};
const def=id=>state.definitions.find(d=>d.id===id);
let bs=taskJobsPanel(def('tb'));
assert(bs.includes('data-autonomy-case="cb" data-enabled="true"')&&bs.includes('启用自动化'),'boss row has no enable toggle: '+bs);
assert(bs.includes('自动化未启用'),'boss row does not say automation is off');
state.cases[0].autonomy={enabled:true,revision:2};bs=taskJobsPanel(def('tb'));
assert(bs.includes('data-autonomy-case="cb" data-enabled="false"')&&bs.includes('停用自动化')&&bs.includes('自动化已启用'),'boss row has no disable toggle');
assert(!taskJobsPanel(def('tl')).includes('data-autonomy-case'),'liepin overview duplicates the toggle');
''')


def test_search_preset_form_has_city_and_companies_12_23():
    # 12-23 管理员：岗位页“猎聘搜索条件”也能固定城市和公司名称。
    run_js(r'''
const sum=spSummary({city:'武汉',companies:{scope:'past',words:['甲','乙']}});
assert(JSON.stringify(sum)===JSON.stringify(['城市：武汉','公司名称（曾任）：甲、乙']),'summary '+JSON.stringify(sum));
const c=state.cases.find(x=>x.id==='cl');c.job_sourcing={search_preset:{fixed:{city:'武汉',companies:{scope:'past',words:['甲','乙']}},note:''}};
ui.searchPresetEdit='tl:cl';const html=searchPresetPanel(c);
for(const t of ['name="city"','name="companies_scope"','name="companies_words"'])assert(html.includes(t),'form misses '+t);
assert(/name="city"[^>]*value="武汉"/.test(html),'city not prefilled');
assert(/name="companies_words" value="甲、乙"/.test(html),'companies not prefilled');
assert(/name="companies_scope">(?:(?!<\/select>).)*value="past" selected/.test(html),'companies scope not prefilled');
assert(html.includes('要与猎聘找人页直接列出的城市一致；列表里没有时系统不搜索，当天满 3 次会生成待办。'),'no city hint');
let values={};globalThis.FormData=class{constructor(){}get(k){return values[k]??'';}};
const submit=async v=>{values=v;calls.length=0;const form={dataset:{spSave:'',task:'tl',spCase:'cl',persist:'sp-tl:cl'}};for(const [type,fn] of handlers)if(type==='submit')fn({target:form,preventDefault(){}});await new Promise(r=>setTimeout(r,0));return calls[0];};
let call=await submit({city:' 武汉 ',companies_scope:'past',companies_words:'甲、乙'});
assert(call&&call[0]==='/api/tasks/tl/jobs','no post '+JSON.stringify(calls));
assert(JSON.stringify(call[1].search_preset.fixed)===JSON.stringify({city:'武汉',companies:{scope:'past',words:['甲','乙']}}),'fixed '+JSON.stringify(call[1]));
call=await submit({city:'',companies_scope:'current',companies_words:''});
assert(JSON.stringify(call[1].search_preset.fixed)==='{}','empty fields sent '+JSON.stringify(call[1]));
let error='';guarded=async fn=>{try{await fn();}catch(e){error=e.message;}};
for(const bad of ['甲、乙、丙、丁、戊、己','长'.repeat(21)]){error='';await submit({companies_scope:'current',companies_words:bad});assert(error&&!calls.length,'bad companies accepted: '+bad);}
''', with_agents=True)


def test_search_preset_panel_reads_options_from_the_page_12_23():
    # 12-23：猎聘搜索条件区“读取猎聘选项”：显示上次读取时间和没读到的项，排队时停用；排队名称写明是读取选项。
    run_js(r'''
state.definitions[1].config.case_ids=['cl'];const c=state.cases[1];
let html=searchPresetPanel(c);assert(html.includes('读取猎聘选项')&&!el(html,'data-sp-options').disabled&&html.includes('还没有读取过'),html);
state.liepin_search_options={at:1700000000,fields:{},missing:['school','job_hop']};
html=searchPresetPanel(c);assert(html.includes('T1700000000')&&html.includes('院校要求')&&html.includes('跳槽频率')&&!html.includes('保留以前'),html);
state.liepin_search_options={at:1700000000,fields:{school:['甲']},missing:['school','job_hop']};
html=searchPresetPanel(c);assert(html.includes('其中院校要求保留以前读到的'),html);
await click(el(html,'data-sp-options'));assert(calls.some(x=>x[0]==='/api/platform-search-options'&&x[1].platform==='liepin'),JSON.stringify(calls));
state.liepin_search_options={pending:true,waiting:'<b>时段外'};
html=searchPresetPanel(c);assert(el(html,'data-sp-options').disabled&&html.includes('&lt;b&gt;时段外')&&!html.includes('<b>时段外'),html);
const q=errandQueue([{kind:'search_options',status:'pending'}]);assert(q.waiting.length===1&&errandName(q.waiting[0])==='读取猎聘搜索条件选项',JSON.stringify(q));
''',with_agents=True)


def test_search_preset_form_picks_from_the_page_options_12_23():
    # 12-23：期望城市、统招、院校、活跃度、跳槽频率从读到的选项里选；没读过选项时停用并提示先读取；存着的旧值不在选项里要标出来、不能悄悄丢掉。
    run_js(r'''
const five=['expected_city','enrollment','school','active','job_hop'],names=['期望城市','统招要求','院校要求','活跃度','跳槽频率'];
const c=state.cases.find(x=>x.id==='cl');c.job_sourcing={search_preset:{fixed:{active:'旧<活跃'},note:''}};ui.searchPresetEdit='tl:cl';
const label=(html,name)=>{const m=html.match(new RegExp('<label>'+name+'(?:(?!</label>).)*</label>'));assert(m,'missing '+name+' '+html);return m[0];};
let html=searchPresetPanel(c);
for(const [i,n] of names.entries())if(five[i]!=='active'){const l=label(html,n);assert(/<select disabled/.test(l)&&l.includes('请先读取猎聘选项')&&!html.includes('name="'+five[i]+'"'),n+' not disabled '+l);}
// 存着旧值又没读过选项：可以保留（保存时服务端请先读取）或清掉，不用隐藏域
const kept=label(html,'活跃度');assert(kept.includes('name="active"')&&!kept.includes('disabled')&&kept.includes('<option value="">不固定</option>')&&/<option value="旧&lt;活跃" selected>旧&lt;活跃（请先读取猎聘选项/.test(kept)&&!html.includes('type="hidden"'),kept);
state.liepin_search_options={at:1,fields:{expected_city:['武汉'],enrollment:['选项甲'],school:['选项丁'],active:['选项乙'],job_hop:['选项丙']},missing:[]};
c.job_sourcing.search_preset.fixed.enrollment='选项甲';html=searchPresetPanel(c);
for(const k of five)assert(html.includes('<select id="sp-cl-'+k+'" name="'+k+'"')&&!new RegExp('<input[^>]*name="'+k+'"').test(html),k+' is not a select');
assert(/<option value="选项甲" selected>选项甲</.test(label(html,'统招要求')),'enrollment not prefilled');
assert(label(html,'活跃度').includes('<option value="旧&lt;活跃" selected>旧&lt;活跃（猎聘上没有这一项，请重选）</option>'),label(html,'活跃度'));
assert(!label(html,'期望城市').includes('请重选'),'unset field flagged');
let values={};globalThis.FormData=class{constructor(){}get(k){return values[k]??null;}};
const submit=async v=>{values=v;calls.length=0;const form={dataset:{spSave:'',task:'tl',spCase:'cl',persist:'sp-tl:cl'}};for(const [type,fn] of handlers)if(type==='submit')fn({target:form,preventDefault(){}});await new Promise(r=>setTimeout(r,0));return calls[0][1].search_preset.fixed;};
const all={expected_city:'武汉',enrollment:'选项甲',school:'选项丁',active:'选项乙',job_hop:'选项丙'};
const sent=await submit(all);assert(five.every(k=>sent[k]===all[k])&&Object.keys(sent).length===5,JSON.stringify(sent));
assert(Object.keys(await submit({})).length===0,'empty fields sent');
const want=['期望城市：武汉','统招要求：选项甲','院校要求：选项丁','活跃度：选项乙','跳槽频率：选项丙'];
const sum=spSummary(all);for(const t of want)assert(sum.includes(t),t+' '+JSON.stringify(sum));
ui.searchPresetEdit=null;c.search_recent=[{at:1,conditions:all,total:9,not_applied:['school','keywords','<b>']},{at:2,conditions:all,total:9,not_applied:[]}];
html=searchPresetPanel(c);assert(html.includes('没生效：院校要求、关键词、&lt;b&gt;')&&html.split('没生效').length===2,html);
// 12-23 终审：没填上的公司、职位名称、工龄、学历等也写中文名
c.search_recent=[{at:1,conditions:all,total:9,not_applied:['companies','titles','years','education','keywords_mode','titles_scope','companies_scope','unified','industry','current_title','unticked_hide_viewed','unticked_hide_chat']}];
html=searchPresetPanel(c);assert(html.includes('没生效：公司名称、职位名称、工作年限、学历、关键词方式、职位名称范围、公司名称范围、统招、当前行业、当前职位、隐藏已查看、隐藏已沟通</span>'),html);
''',with_agents=True)


def test_rehearsal_shows_the_admin_conditions_12_23():
    # 12-23：首聊演练记录里的实际条件和“页面上没填”也认得新增的几项。
    run_js(r'''
const reh=rehearsalConditions({expected_city:'武汉',enrollment:'选项甲',school:'选项丁',active:'选项乙',job_hop:'选项丙'});
assert(reh==='期望城市：武汉；统招要求：选项甲；院校要求：选项丁；活跃度：选项乙；跳槽频率：选项丙',reh);
for(const [k,n] of [['expected_city','期望城市'],['enrollment','统招要求'],['school','院校要求'],['job_hop','跳槽频率']])assert(RH_SKIP[k]===n,'RH_SKIP '+k);
''',with_sourcing=True)


def test_search_preset_form_keeps_unsaved_edits_on_rerender_12_23():
    # 12-23 审查：rememberForms 只记有 id 的输入；没有 id 时，点“读取猎聘选项”引起的重画会丢掉没保存的修改。重新点“编辑”从已保存的内容开始。
    run_js(r'''
const c=state.cases.find(x=>x.id==='cl');c.job_sourcing={search_preset:{fixed:{active:'旧'},note:''}};ui.searchPresetEdit='tl:cl';
const html=searchPresetPanel(c),tags=html.match(/<(?:input|select|textarea)[^>]*>/g).filter(t=>/ name="/.test(t)),ids=tags.map(t=>(t.match(/ id="([^"]+)"/)||[])[1]);
assert(tags.length===13&&ids.every((id,i)=>id==='sp-cl-'+tags[i].match(/ name="([^"]+)"/)[1])&&new Set(ids).size===ids.length,JSON.stringify(ids));
ui.searchPresetEdit=null;ui.forms={'sp-tl:cl':{'sp-cl-note':{value:'取消掉的修改'}},other:{}};
const b={dataset:{spEdit:'tl:cl'},closest(q){return q.includes('data-sp-edit')?b:null;}};for(const [type,fn] of handlers)if(type==='click')fn({target:b,preventDefault(){}});
assert(ui.searchPresetEdit==='tl:cl'&&!ui.forms['sp-tl:cl']&&ui.forms.other,'old edits restored');
''',with_agents=True)


BIND_SETUP = r'''
const lc=state.cases[1];lc.platform_source={encrypt_id:'11112222'};lc.editable_config={revision:1,jd:'',execution:{outreach_terms:[],resume_receipt_message:''},filters:[],greeting:'',plan:{},faq:[],facts:[]};
const job={encrypt_id:'11112222',title:'数据工程师',detail:'上海',status_text:'正在发布'};
const jobsData=(d={})=>{ui.platformJobs={'liepin:':{data:{read_at:5,jobs:[job],pending:[],recent:[],...d},at:Date.now()}};};
globalThis.platformMustHaves=()=>'';globalThis.rehearsalPanel=()=>'';
ui.view='sourcing';ui.jobTab='jd';
'''


def test_job_list_and_detail_offer_bind_for_unbound_liepin_job_12_24():
    # 12-24 管理员：岗位列表只写“尚未绑定猎聘职位”，绑定按钮藏在“新增岗位 → 来源：猎聘”里，找不到。列表和详情直接给按钮。
    run_js(BIND_SETUP + r'''
jobsData();
for(const [name,h] of [['list',sourcing()],['detail',jobDetail(lc)]]){
 assert((h.match(/data-platform-bind=/g)||[]).length===1,name+' should offer exactly one bind button');
 calls.length=0;ui.case=null;await click(el(h,'data-platform-bind="liepin"'));
 const posts=calls.filter(c=>c[1]);
 assert(JSON.stringify(posts)===JSON.stringify([['/api/boss/jobs/bind',{platform:'liepin',case_id:'cl',encrypt_ids:['11112222']}]]),name+' posts '+JSON.stringify(calls));
 assert(calls.some(c=>c[0].startsWith('/api/boss/jobs?platform=liepin')),name+' does not reload the queue after binding');
 assert(ui.view==='sourcing'&&!ui.case,name+' bind click navigated');
 jobsData();}
''', with_sourcing=True)


def test_job_page_bind_entry_follows_queue_and_list_12_24():
    run_js(BIND_SETUP + r'''
const views=()=>[sourcing(),jobDetail(lc)];
jobsData({pending:[{id:'p',kind:'job_bind',encrypt_id:'11112222',status:'pending',waiting:'本小时整页跳转不够'}]});
for(const h of views())assert(h.includes('绑定排队中')&&!h.includes('data-platform-bind'),'queued bind still offers the button');
assert(jobDetail(lc).includes('本小时整页跳转不够'),'detail misses the waiting reason');
jobsData({pending:[{id:'p',kind:'job_bind',encrypt_id:'11112222',status:'running'}]});
for(const h of views())assert(h.includes('正在绑定')&&!h.includes('绑定排队中'),'running bind shown as queued');
jobsData({jobs:[]});
for(const h of views())assert(h.includes('请先刷新职位列表')&&!h.includes('data-platform-bind'),'unlisted job must not offer bind');
calls.length=0;await click(el(jobDetail(lc),'data-platform-refresh="liepin"'));
assert(JSON.stringify(calls[0])===JSON.stringify(['/api/boss/jobs/refresh',{platform:'liepin'}]),'refresh '+JSON.stringify(calls));
// 职位列表还没取回来时不下结论
ui.platformJobs={};for(const h of views())assert(!h.includes('请先刷新职位列表')&&!h.includes('data-platform-bind'),'judged before the list was loaded');
// 已绑定的猎聘岗位和 BOSS 岗位不出现，也不为它们读取
lc.platform_job={platform:'liepin',encrypt_id:'11112222',title:'数据工程师'};ui.platformJobs={};calls.length=0;
for(const h of views())assert(!h.includes('data-platform-bind')&&!h.includes('data-job-bind'),'bound job still offers bind');
assert(!calls.some(c=>c[0].startsWith('/api/boss/jobs?platform=')),'read the liepin list with nothing to bind');
''', with_sourcing=True)


def test_errand_failure_disappears_once_the_same_work_succeeded_12_24():
    # 12-24 现场：猎聘重新登录、职位列表已读到，面板仍写“最近一次未完成：猎聘登录已失效”。recent 按时间倒序。
    run_js(BIND_SETUP + r'''
const fail=(kind,extra={})=>({id:'f',kind,status:'failed',error:'登录已失效',...extra}),ok=(kind,extra={})=>({id:'d',kind,status:'done',...extra}),A={encrypt_id:'a',title:'甲'},B={encrypt_id:'b',title:'乙'};
const cases=[['later list read',[ok('job_list'),fail('job_list')],false],['failure is the latest',[fail('job_list'),ok('job_list')],true],
 ['other kind succeeded',[ok('job_bind',A),fail('job_list')],true],['same job bound later',[ok('job_bind',A),fail('job_bind',A)],false],
 ['another job bound later',[ok('job_bind',B),fail('job_bind',A)],true],['bound without JD, JD read later',[ok('jd_read',A),fail('job_bind',A)],false],
 ['older unresolved failure behind a resolved one',[ok('job_list'),fail('job_list'),fail('job_bind',A)],true]];
for(const [name,recent,shown] of cases){
 jobsData({recent});assert(platformJobsPanel('liepin',null).includes('登录已失效')===shown,'liepin: '+name);
 ui.bossJobs={jobs:[],pending:[],recent};ui.bossJobsAt=Date.now();assert(bossJobPicker().includes('登录已失效')===shown,'boss: '+name);}
''', with_sourcing=True)


def test_stalled_bind_offers_continue_and_auto_one_does_not_12_25():
    # 12-25 现场：猎聘一次只绑 1 个，00:03 自动继续做完第二个后，第三个没有下次时间、系统不再自动做；页面不能写“不用重复点”，要给继续的按钮。
    run_js(BIND_SETUP + r'''
const p={id:'p',kind:'job_bind',encrypt_id:'11112222',title:'数据工程师',status:'pending'};
for(const [name,view] of [['list',()=>sourcing()],['detail',()=>jobDetail(lc)]]){
 jobsData({pending:[p]});const h=view();
 assert(h.includes('绑定排队中')&&h.includes('继续处理')&&!h.includes('不用重复点'),name+' does not offer to continue');
 calls.length=0;await click(el(h,'data-platform-refresh="liepin"'));
 assert(JSON.stringify(calls[0])===JSON.stringify(['/api/boss/jobs/refresh',{platform:'liepin'}]),name+' continue posts '+JSON.stringify(calls));
 jobsData({pending:[{...p,waiting:'约 00:03 自动继续',auto:true,next_at:Date.now()/1000+600}]});
 assert(!view().includes('data-platform-refresh'),name+' offers to continue one that resumes by itself');}
''', with_sourcing=True)


def test_report_upload_card_12_26():
    run_js(r'''
ui.view='environments';ui.opsReport={at:Date.now(),data:{settings:{enabled:false,repo:null,machine:null,token_ready:false},uploads:[]}};
let h=environmentsView();assert(h.includes('日报上传')&&h.includes('请在 data/docker/ops.env 填写 CLOAKUP_OPS_TOKEN 后重启'),'token hint');
assert(!/type="password"/.test(h)&&!/name="token"/.test(h),'no token input');
assert(h.match(/<button[^>]*data-ops-test[^>]*>/)[0].includes('disabled'),'test needs token');
ui.opsReport.data={settings:{enabled:true,repo:'a/b',machine:'pc-1',token_ready:true},uploads:[{id:'2026-12-07:boss',status:'failed',at:1,error:'<x>'}]};
h=environmentsView();assert(h.includes('value="a/b"')&&h.includes('value="pc-1"')&&h.includes('&lt;x&gt;'),'values');
await click(el(h,'data-ops-test'));assert(calls.some(([p,b])=>p==='/api/ops-report/test'&&b),'test request');
globalThis.FormData=class{constructor(f){this.f=f;}get(k){return this.f.fields[k]??null;}};
for(const [type,fn] of handlers)if(type==='submit')fn({preventDefault(){},target:{id:'ops-report-form',dataset:{},fields:{repo:'a/b',machine:'pc-2',enabled:'on'}}});
await new Promise(r=>setTimeout(r,0));const sent=calls.filter(([p])=>p==='/api/ops-report/settings');
assert(sent.length===1&&JSON.stringify(sent[0][1])==='{"repo":"a/b","machine":"pc-2","enabled":true}','save request '+JSON.stringify(sent));
''')


def test_validation_result_names_jobs_without_saved_facts_12_27():
    run_js(r'''
const out=missingFactsNote({missing_facts:['岗位甲<']});
assert(out.includes('岗位甲&lt;')&&out.includes('首聊'),'note misses the job or the effect: '+out);
state.definitions=[{id:'t',revision:1,config:{case_ids:['c']}}];const act=jobTodoActions({kind:'job_facts_missing',task_id:'t',case_id:'c'});
assert(act.includes('data-job-focus="c"')&&act.includes('打开岗位与事实')&&!act.includes('重新验收'),'todo button: '+act);
assert(jobTodoHint({kind:'job_facts_missing'}).includes('岗位与事实')&&jobTodoHint({kind:'job_not_validated'}).includes('重新验收'),'todo hint');
assert(missingFactsNote({})===''&&missingFactsNote(null)==='','note shown without missing jobs');
state.agent_workspace={releases:[],drafts:[],sessions:[],tests:[{id:'x',draft_id:'d',mode:'validate',status:'passed',draft_revision:1,signature:'s',summary:{passed:1,total:1},missing_facts:['岗位甲']}]};
assert(taskScopedValidation({id:'t',revision:1},{id:'d',revision:1,signature:'s'},'facts').includes('岗位甲'),'validation card does not name the job');
''', with_agents=True)
