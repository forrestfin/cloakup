"""Local browser access classification. Never returns page contents to a model."""
import json
import re
from functools import lru_cache
from urllib.parse import urlparse

from .boss_access import host_pattern as BOSS_HOST_PATTERN
from .boss_selectors import selector


def is_boss_url(url):
    host=urlparse(url).hostname or ''
    return host=='zhipin.com' or host.endswith('.zhipin.com')


def boss_login_required(obs):
    if not is_boss_url(obs.url): return False
    path=urlparse(obs.url).path.lower()
    elements=getattr(obs,'elements',[])
    labels={e.label.strip() for e in elements}
    return (any(token in path for token in ('/web/user','/login','/passport','/signin'))
            or bool(labels & {'登录/注册','扫码登录','密码登录','短信登录'})
            or any(getattr(e,'raw',{}).get('type')=='password' for e in elements))


# 平台风险提示：出现就立即暂停任务交给管理员，不等提示消失、不自动重启（2026-11-28 第一批 D）。验证码类校验不在此列。
# 11-28：另一套环境 15:46 出现一闪而过的“不要使用外挂插件工具”（反自动化工具的硬风控）却没被认出。同类硬风控提示一律即停交给管理员。
# 只在平台提示的位置（toast、对话框等）认；候选人消息、简历里同样字样不算（只进整页兜底提醒）。
# 12-24 BOSS 现场（issue #86，管理员确认）：“账号可能存在异常访问行为，请完成以下验证”按一般风控，不当成登录失效或普通验证码。
RISK_NOTICES=('操作过于频繁','环境存在异常','账号存在异常','异常访问行为','外挂','插件工具','第三方工具','违规','封禁','限制使用')
# 11-28 外挂警告加固 B：硬风控（反自动化类警告）停得更久——管理员恢复后当天和次日都不首聊；其余为一般风控，只停恢复当天。
HARD_RISK_NOTICES=('外挂','插件工具','第三方工具','违规','封禁','限制使用')


# 11-29 猎聘审阅修复 A1：平台另加的风险词（按地址规则登记，猎聘见 liepin_access.EXTRA_RISK_WORDS）。这些平台的真实风控字样还没见过，
# 另加的词一律按硬风控（冷静期照算）；unlimited 是该平台不限字数的提示位置（模态弹窗）的 CSS。只进该平台自己的页面脚本：
# BOSS 没有登记，BOSS 的页面脚本、词表和级别逐字不变。
PLATFORM_RISK={}
PLATFORM_HARD_NOTICES=set()
# 12-24：登记了自己词表的平台（猎聘）不用这几个词：猎聘的“异常”本来就按硬风控，先命中这里反而会降成一般风控。
SHARED_ONLY_WHEN_UNREGISTERED=('异常访问行为',)


def register_platform_risk(host_pattern,words,unlimited=''):
    PLATFORM_RISK[host_pattern]={'words':tuple(w for w in words if w not in RISK_NOTICES),'unlimited':unlimited}
    PLATFORM_HARD_NOTICES.update(PLATFORM_RISK[host_pattern]['words'])
    risk_scripts.cache_clear()


def _platform_words(host_pattern):
    """该平台页面脚本用的 (全部风险词, 硬风控词, 不限字数的提示位置 CSS)；没登记的（BOSS）就是通用词表。"""
    extra=PLATFORM_RISK.get(host_pattern) or {}
    shared=tuple(w for w in RISK_NOTICES if w not in SHARED_ONLY_WHEN_UNREGISTERED) if extra else RISK_NOTICES
    return (*shared,*extra.get('words',())),(*HARD_RISK_NOTICES,*extra.get('words',())),extra.get('unlimited','')


# 12-24 issue #86：BOSS 登录失效、要求人工验证与风险提示走同一条“立即停下、只能管理员恢复”的路（workbench.platform_risk_stop），级别 access。
ACCESS_NOTICES={'登录失效':'login_required','要求人工验证':'verification_required'}


def access_notice(code):return next(k for k,v in ACCESS_NOTICES.items() if v==code)


def risk_level(notice):
    if notice in ACCESS_NOTICES:return 'access'
    return 'hard' if notice in HARD_RISK_NOTICES or notice in PLATFORM_HARD_NOTICES else 'general'


def risk_record_level(risk):
    """成员记录 platform_risk 的级别；写入 level 之前的旧记录按提示词判断。"""
    return (risk or {}).get('level') or risk_level((risk or {}).get('text'))


# 11-28 警告后降强度：硬风控之后账号冷静 3 个自然日（上海时间，与 autonomy.day_key 一致），期间不做任何自动操作，系统和管理员的启动／恢复都被拒绝。
# 提示出现在 D 日：D 日余下时间到 D+3 日 24 点都在冷静期，D+4 日 0 点起才可由管理员恢复。天数只能调大（更严）。
HARD_RISK_COOLDOWN_DAYS=3


def risk_cooldown_until(risk):
    """硬风控记录的冷静期结束时刻（D+4 日 0 点的时间戳）；没有记录或不是硬风控返回 None。一般风控被后来的硬风控升级时从升级时刻起算。"""
    if not risk or not risk.get('at') or risk_record_level(risk)!='hard':return None
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    day=datetime.fromtimestamp(max(risk['at'],risk.get('upgraded_at') or 0),ZoneInfo('Asia/Shanghai')).replace(hour=0,minute=0,second=0,microsecond=0)
    return (day+timedelta(days=HARD_RISK_COOLDOWN_DAYS+1)).timestamp()


# Fix round 1：账号级冷静期记录（库里 platform_risk_cooldown/boss）。任何一次硬风控都刷新它：任务全部停止／完成、或任务已因风险提示暂停时同样记下。
COOLDOWN_KIND='platform_risk_cooldown'


def note_hard_risk(db,notice,now=None,*,platform='boss'):
    """记下这次硬风控，返回冷静期结束时刻。冷静期按平台各自记（库里 platform_risk_cooldown/<平台>，BOSS 仍是 boss）。"""
    import time
    record={'id':platform,'text':notice,'at':time.time() if now is None else now,'level':'hard'}
    db.put(COOLDOWN_KIND,platform,record)
    return risk_cooldown_until(record)


class IncidentCooldown(float):
    """7 天内第二次账号异常的冷静期结束时刻（account_incident）：就是个时间戳，cooldown_text 据此换一句说明。"""


def cooldown_end(db,now=None,*,platform='boss'):
    """账号还在硬风控冷静期内：返回结束时刻；否则 None。看账号级记录和各任务成员记录里最晚的一个，冷静期按账号算，不分任务。
    11-29 猎聘第 2 批：按平台各自算，只看该平台的账号级记录和该平台环境的任务（没有 environment_id 的旧记录按 BOSS）。"""
    import time
    from .sourcing_platform import adapter_for
    from .account_execution import BOSS_ENV
    now=time.time() if now is None else now
    env=adapter_for(platform).environment_id
    try:account=db.get(COOLDOWN_KIND,platform)
    except (FileNotFoundError,KeyError):account=None
    records=[account if isinstance(account,dict) else None,*(m.get('platform_risk') for m in db.list('account_task') if m.get('environment_id',BOSS_ENV)==env)]
    end=max((risk_cooldown_until(r) or 0 for r in records),default=0)
    if platform=='boss':
        from .account_incident import cooldown_until
        again=cooldown_until(db) or 0
        if again>end:end=IncidentCooldown(again)
    return end if end>now else None


def cooldown_text(end,label='BOSS'):
    """冷静期说明：到哪天结束、哪天起可恢复、期间要人做什么。label：平台显示名（平台适配的 label；BOSS 不传，文字与原来相同）。"""
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    first=datetime.fromtimestamp(end,ZoneInfo('Asia/Shanghai'));last=first-timedelta(days=1)
    if isinstance(end,IncidentCooldown):
        return (f'{label} 账号 7 天内第二次出现账号异常，停到 {last.month}月{last.day}日 24 点，{first.month}月{first.day}日 0 点起才能由管理员恢复任务；'
                f'账号异常指登录失效、要求验证或风险提示，期间系统不做任何自动操作，请人工登录 {label} 处理消息')
    return (f'平台反自动化类警告后的冷静期（{HARD_RISK_COOLDOWN_DAYS} 个自然日）到 {last.month}月{last.day}日 24 点结束，{first.month}月{first.day}日 0 点起才能由管理员恢复任务；'
            f'冷静期内系统不做任何自动操作，请人工登录 {label} 处理消息')


class PlatformRiskNotice(Exception):
    """页面出现平台风险提示。不是 SourcingError：单条会话的容错不能把它当成一条会话的问题吞掉。"""
    reason='platform_risk_notice'
    def __init__(self,notice):super().__init__(('BOSS 账号异常：' if notice in ACCESS_NOTICES else '平台出现风险提示：')+notice);self.notice=notice


# 11-28 终审：风险提示只在平台提示的位置找，不看整页文字。候选人消息、列表摘要、简历里也可能出现这几个词（例如测试岗位的简历写“环境存在异常”），
# 命中就是整单即停加当天不首聊。认的位置：toast、对话框、alert、notice 节点（文字不超过 200 字），以及没有候选人区域、文字不超过 300 字的整页提示（只看主页面）。
# 不认的位置：会话行、消息列表、简历／详情（含 page_health.MENU_SKIP 的候选人区域与输入控件），以及简历、详情、预览类内嵌页。
CANDIDATE_AREAS=selector('areas.candidate')
RISK_AREAS=CANDIDATE_AREAS+',[class*="resume"],[class*="message-list"],[class*="chat-record"]'
RISK_SKIP=RISK_AREAS+',button,input,textarea,[contenteditable="true"]'
RISK_SURFACES='[role="alert"],[role="alertdialog"],[role="dialog"],[role="status"],[aria-modal="true"],[class*="toast"],[class*="dialog"],[class*="modal"],[class*="popup"],[class*="notice"],[class*="alert"]'
RISK_FRAME_SKIP=r'resume|detail|preview|pdf'
# 11-28 外挂警告加固 A：一闪而过的提示（toast 只停留两三秒）常落在两次检查之间。在 CloakBrowser 的隔离环境里挂只读记录器（MutationObserver，
# 不改页面 DOM、不进页面主环境，只在 BOSS 页面上挂），只记新出现、文字变化或 class/style/hidden 变化、落在上面同样认的提示位置上的风险词和时间
# （不存提示全文、不存候选人内容），最多 20 条。RISK_FLASH_JS 每次检查时没挂就挂上并取出缓冲（risk_flash，与当场看到的 risk_notice 分开）。
# Fix round 1：CloakBrowser 换隔离环境（跳转、SPA 换路由、读超时后重建）时旧环境里的观察器没人取也不会断开：10 分钟没被取过就自行断开；
# 同一环境里标记还在、没断开就不重复挂。Fix round 2：先用 textContent 快速判断有没有风险词，没有就不读 innerText、不算布局。
# 猎聘第一批：地址规则由平台适配的 access.host_pattern 给出（BOSS 为 boss_access.host_pattern），生成的 BOSS 脚本与改造前逐字相同。
_RECORDER_TEMPLATE=r"""if((!window.__cloakupRiskRec||window.__cloakupRiskRec.dead)&&typeof MutationObserver==='function'&&document.documentElement&&/__HOST__/.test(location.hostname||'')){
 const old=window.__cloakupRiskRec,buf=old?old.buf:[],re=/__WORDS__/,vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const look=(e,retry)=>{if(!e||!e.isConnected)return;const raw=e.textContent||'';if(raw.length>4000__RAWLIMIT__||!re.test(raw))return;
  if(e.closest(__SKIP__)||e.querySelector(__AREAS__)__EXCL__)return;
  if(!vis(e)){if(retry)setTimeout(()=>look(e,false),400);return}
  const t=(e.innerText||'').trim(),m=__LEN__&&t.match(re);
  if(m&&buf.length<20&&!(buf.length&&buf[buf.length-1].word===m[0]))buf.push({word:m[0],at:Date.now()});};
 const surfaces=(n,deep)=>{const e=n&&(n.nodeType===1?n:n.parentElement);if(!e)return [];const up=e.closest(__SURFACES__),out=up?[up]:[];
  if(deep&&n.nodeType===1)out.push(...e.querySelectorAll(__SURFACES__));return out;};
 const rec={buf,last:Date.now(),dead:false,drain:()=>{rec.last=Date.now();return buf.splice(0,buf.length)}};
 const ob=new MutationObserver(ms=>{if(Date.now()-rec.last>600000){ob.disconnect();rec.dead=true;return}
  for(const m of ms)for(const n of (m.type==='childList'?Array.from(m.addedNodes||[]):[m.target]))for(const e of surfaces(n,m.type==='childList'))look(e,true);});
 ob.observe(document.documentElement,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['class','style','hidden']});
 window.__cloakupRiskRec=rec;}"""


def _exclude_parts(exclude)->tuple[str,str]:
    """exclude：CSS 选择器，或 (CSS 选择器, JS 判断函数) 二元组。判断函数写成 JS 表达式 `e=>布尔`，对提示位置（或整页 body）返回真就不认（猎聘：只在首页排除常驻公告，终审 Important 4）。"""
    if isinstance(exclude,tuple):return exclude[0] or '',exclude[1] or ''
    return exclude or '',''


def _exclude_js(exclude,node='e')->str:
    """11-29 猎聘第 2 批：排除区域（CSS 选择器）的判断片段，命中它或含有它的提示位置都不认；再加上可选的 JS 判断函数。不排除时为空串（BOSS 脚本逐字不变）。"""
    css,fn=_exclude_parts(exclude)
    return (f'||{node}.closest({json.dumps(css)})||{node}.querySelector({json.dumps(css)})' if css else '')+(f'||({fn})({node})' if fn else '')


def _length_parts(unlimited:str)->tuple[str,str]:
    """提示文字的字数限制：(当场检查与记录器里的 200 字判断, 记录器 4000 字预筛的附加条件)。unlimited（CSS）里的提示位置不限字数；不给时与原来逐字相同。"""
    if not unlimited:return 't.length<=200',''
    return f'(t.length<=200||e.matches({json.dumps(unlimited)}))',f'&&!e.matches({json.dumps(unlimited)})'


def recorder_script(host_pattern:str,exclude:str|tuple[str,str]='')->str:
    """只在地址（hostname）匹配 host_pattern 的页面上挂的只读记录器片段；host_pattern 是 JS 正则写法，不含 '/'。
    exclude 是 CSS 选择器：落在它里面（或含有它）的提示位置的变动不记录（猎聘首页常驻公告）。BOSS 不传，生成的脚本与快照逐字相同。"""
    if '/' in host_pattern:raise ValueError('host_pattern 不能含 /：'+host_pattern)
    length,raw=_length_parts(_platform_words(host_pattern)[2])
    return _RECORDER_TEMPLATE.replace('__HOST__',host_pattern).replace('__EXCL__',_exclude_js(exclude)).replace('__LEN__',length).replace('__RAWLIMIT__',raw)


RISK_RECORDER=recorder_script(BOSS_HOST_PATTERN)
# 当场检查：提示位置上命中的词；一个或几个提示里同时有一般和硬风控词时报硬风控（Fix round 1）。
_NOTICE_BODY=(r"""(()=>{const re=/__WORDS__/g,top=window===window.top,hard=/^(?:__HARD__)$/;
 if(!top&&/__FRAMES__/i.test(location.href))return null;
 const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0},found=[];
 for(const e of document.querySelectorAll(__SURFACES__)){if(!vis(e)||e.closest(__SKIP__)||e.querySelector(__AREAS__)__EXCL__)continue;
  const t=(e.innerText||'').trim();if(__LEN__)found.push(...(t.match(re)||[]));}
 const b=document.body;if(!found.length&&top&&b&&!b.querySelector(__AREAS__)__BODYEXCL__){const t=(b.innerText||'').trim();if(t.length<=300)found.push(...(t.match(re)||[]));}
 return found.find(x=>hard.test(x))||found[0]||null;})()""".replace('__FRAMES__',RISK_FRAME_SKIP)
 .replace('__SURFACES__',json.dumps(RISK_SURFACES)).replace('__SKIP__',json.dumps(RISK_SKIP)).replace('__AREAS__',json.dumps(RISK_AREAS)))


def risk_notice_script(exclude:str|tuple[str,str]='',host_pattern:str='')->str:
    """当场检查的页面脚本；exclude（CSS 选择器，或带 JS 判断函数的二元组）里的提示位置不认，页面上有它（判断函数对 body 为真）时也不做整页短文字兜底。不传时就是 RISK_NOTICE_JS。
    host_pattern：登记过另加风险词的平台（register_platform_risk）用它的词表，它的模态弹窗不限字数（11-29 猎聘审阅修复 A1）。"""
    css,fn=_exclude_parts(exclude)
    body=(f'&&!b.querySelector({json.dumps(css)})' if css else '')+(f'&&!({fn})(b)' if fn else '')
    words,hard,unlimited=_platform_words(host_pattern)
    return (_NOTICE_BODY.replace('__EXCL__',_exclude_js(exclude)).replace('__BODYEXCL__',body).replace('__LEN__',_length_parts(unlimited)[0])
            .replace('__HARD__','|'.join(hard)).replace('__WORDS__','|'.join(words)))


RISK_NOTICE_JS=risk_notice_script()


def _recorder_script(body,recorder=None,words=RISK_NOTICES,hard=HARD_RISK_NOTICES):
    return (body.replace('__RECORDER__',RISK_RECORDER if recorder is None else recorder).replace('__HARD__','|'.join(hard)).replace('__WORDS__','|'.join(words))
            .replace('__FRAMES__',RISK_FRAME_SKIP).replace('__SURFACES__',json.dumps(RISK_SURFACES)).replace('__SKIP__',json.dumps(RISK_SKIP)).replace('__AREAS__',json.dumps(RISK_AREAS)))


# 没挂就挂上，再取出缓冲：返回缓冲里的词（有硬风控词优先），没有返回 null。observe、HEALTH_JS、RECOVERY_GUARD_JS 以 risk_flash 内嵌；
# 跳转、刷新、点菜单离开前由 BrowserSession.read_risk_flash 单独读一次（只读、不计页面操作预算）。
_FLASH_BODY=r"""(()=>{const top=window===window.top,hard=/^(?:__HARD__)$/;if(!top&&/__FRAMES__/i.test(location.href))return null;
 __RECORDER__
 const rec=window.__cloakupRiskRec;if(!rec)return null;const words=rec.drain().map(x=>x.word);
 return words.find(x=>hard.test(x))||words[0]||null;})()"""
RISK_FLASH_JS=_recorder_script(_FLASH_BODY)
# 页面跳转、刷新后由 BrowserSession._settle 只读重新挂上（已挂过且没断开的直接返回 true）。
_INSTALL_BODY=r"""(()=>{const top=window===window.top;if(!top&&/__FRAMES__/i.test(location.href))return false;
 __RECORDER__
 return !!window.__cloakupRiskRec;})()"""
RISK_RECORDER_JS=_recorder_script(_INSTALL_BODY)


@lru_cache(maxsize=16)
def risk_scripts(host_pattern:str,exclude:str|tuple[str,str]='')->tuple[str,str]:
    """按平台地址规则（和要排除的区域）生成 (取出缓冲的 RISK_FLASH_JS, 挂上记录器的 RISK_RECORDER_JS)，按参数缓存；BOSS 直接用模块常量。"""
    if host_pattern==BOSS_HOST_PATTERN and not exclude:return RISK_FLASH_JS,RISK_RECORDER_JS
    recorder=recorder_script(host_pattern,exclude);words,hard,_=_platform_words(host_pattern)
    return _recorder_script(_FLASH_BODY,recorder,words,hard),_recorder_script(_INSTALL_BODY,recorder,words,hard)


def pick_risk(*words):
    """几个检查结果里取一个：有硬风控词优先，其次第一个；都不是风险词返回 None。"""
    hits=[w for w in words if w in RISK_NOTICES or w in PLATFORM_HARD_NOTICES]  # 平台另加的词只会由该平台自己的页面脚本读出（BOSS 脚本读不出）
    return next((w for w in hits if risk_level(w)=='hard'),hits[0] if hits else None)


def state_risk(state):
    """一次只读检查（observe raw、HEALTH_JS、RECOVERY_GUARD_JS）里的风险提示：返回 (词, 来源)，来源 surface＝当场看到，flash＝记录器取出；没有返回 (None, None)。"""
    state=state if isinstance(state,dict) else {}
    word=pick_risk(state.get('risk_notice'),state.get('risk_flash'))
    if not word:return None,None
    return word,('surface' if state.get('risk_notice')==word else 'flash')


def frame_risk_notice(frame_url,state,key='risk_notice'):
    """内嵌页面读到的风险提示（key＝risk_notice 或 risk_flash）；简历、详情、预览类内嵌页一律不算。"""
    notice=(state or {}).get(key)
    return None if not notice or re.search(RISK_FRAME_SKIP,frame_url or '',re.I) else notice


def boss_risk_notice(obs):
    """平台提示位置上命中的风险提示（observe 的 raw['risk_notice']，由 RISK_NOTICE_JS 读出；或记录器取出的 raw['risk_flash']），没有返回 None；不看整页文字。"""
    return state_risk(getattr(obs,'raw',{}))[0]


def boss_risk_source(obs):
    return state_risk(getattr(obs,'raw',{}))[1]


def boss_risk_suspect(obs):
    """11-28 终审复核：整页文字（含内嵌页，旧的宽匹配）里有风险词、提示位置却没命中时返回该词，只作兜底提醒，不暂停。"""
    if boss_risk_notice(obs):return None
    text=getattr(obs,'raw',{}).get('text','') or ''
    return next((t for t in RISK_NOTICES if t in text),None)


def stop_for_risk_notice(session,notice,source=None):
    """页面检查（observe、HEALTH_JS、RECOVERY_GUARD_JS）命中风险提示：有执行器上下文（session.manager 与 session.job）时
    先由 manager.platform_risk_stop 立即暂停任务，再抛出 PlatformRiskNotice；即使异常被某处容错吞掉，运行记录上的标记也让本次运行在下一个安全点停下。"""
    manager,job=getattr(session,'manager',None),getattr(session,'job',None)
    if job is not None and callable(getattr(manager,'platform_risk_stop',None)):manager.platform_risk_stop(job,notice,**({'source':source} if source else {}))
    raise PlatformRiskNotice(notice)


def boss_verification_required(obs):
    """只管验证码这类要人工完成的校验（raw challenge）；风险提示由 boss_risk_notice 判断，走即停流程。"""
    return bool(getattr(obs,'raw',{}).get('challenge'))


def boss_access_ready(obs):
    return (is_boss_url(obs.url) and urlparse(obs.url).path.startswith('/web/chat/')
            and not boss_login_required(obs) and not boss_verification_required(obs) and not boss_risk_notice(obs)
            and any(re.fullmatch(r'(沟通|推荐牛人|推荐|职位管理|我的岗位|职位)(?:\s*\d+)?',e.label.strip()) for e in obs.elements))


def can_recover_login(job):
    # Only restart the read-only exploration of legacy failed runs. Never replay
    # implementation or a possibly successful send as an authentication retry.
    error=job.get('error') or ''
    return (job.get('mode')=='automation_task' and job.get('status')=='failed'
            and job.get('phase') in ('readiness','exploration')
            and not any(p.get('phase')=='implementation' for p in job.get('phases',[]))
            and (job.get('failure_kind')=='browser_login'
                 or 'BOSS 已显示登录表单' in error
                 or any('BOSS 已显示登录表单' in (r.get('reason') or '') for r in job.get('recoveries',[]))))
