"""猎聘访问检查：登录、验证、风险提示与看不懂的弹窗（11-29 猎聘第 2 批 Task 6）。签名与 boss_access 转发的同名函数一致。

风险词是 access.RISK_NOTICES／HARD_RISK_NOTICES 加上猎聘另加的 EXTRA_RISK_WORDS（一律按硬风控，11-29 审阅修复 A1），只在弹窗或提示框（access.RISK_SURFACES）里找；
模态弹窗不限字数。猎聘首页有一条常驻合规公告
（页面内嵌的 antd 提示条，role="alert"，文字含多处“违规”），它也落在提示位置上，不排除的话每次打开首页都会按硬风控即停：
当场检查（RISK_NOTICE_JS）、一闪提示记录器（RISK_FLASH_JS／RISK_RECORDER_JS，browser 按 risk_exclude 生成）和整页兜底提醒在首页（根路径、/mainpage/show）
排除公告区域（liepin_selectors 的 areas.notice，且文字与登记的原文 HOME_NOTICE_TEXTS 完全相同，审阅修复 A2），其他页面不排除（终审 Important 4）；所有页面都像 BOSS 一样排除候选人区域；
弹窗（.ant-modal、[role="dialog"]、[aria-modal="true"]）里的风险词照常判定，弹窗不因含提示条整个跳过。
看不懂的模态弹窗（不是风险提示、不是被挤下线）由 STATE_JS 读出标题（只取 .ant-modal-title，只认固定界面用词 DIALOG_TITLES），unknown_dialog 返回给执行器按页面级问题暂停；
这种暂停只能管理员恢复，弹窗自己消失后系统也不继续（审阅修复 A1a：猎聘真实风控字样没见过）。首页公告位置上换了别的、又不含风险词的文字同样按 unknown_dialog 处理。
页面脚本只读：不点击、不滚动、不改页面。obs 的 raw 里 risk_notice／risk_flash 来自 RISK_NOTICE_JS／RISK_FLASH_JS，unknown_dialog／login_notice／risk_suspect 来自 STATE_JS。
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from . import access
from .liepin_selectors import HOME_NOTICE_TEXTS, selector

host_pattern = r'(^|\.)liepin\.com$'
# 11-29 终审 Important 4（控制方裁定）：页面内嵌 antd 警告条（areas.notice）只在猎聘首页（h.liepin.com 根路径、/mainpage/show）排除；
# 其他猎聘页面上内嵌提示条里的风险词照常算风险提示。弹窗（[role=dialog] 等）不因为里面有提示条就整个跳过。候选人区域在所有页面都排除。
HOME_JS = r"(/^h\.liepin\.com$/.test(location.hostname||'')&&/^\/(mainpage\/show\/?)?$/.test(location.pathname||'/'))"
DIALOG_SURFACES = '[role="dialog"],[role="alertdialog"],[aria-modal="true"],[class*="modal"],[class*="dialog"]'
# 11-29 审阅修复 A2：公告按原文认（整块可见文字去掉空白后与 HOME_NOTICE_TEXTS 某一条完全相同）；位置对、文字不对的不排除。
KNOWN_NOTICE_FN = '(n=>' + json.dumps(list(HOME_NOTICE_TEXTS), ensure_ascii=False) + r".includes((n.innerText||'').replace(/\s+/g,'')))"
HOME_NOTICE_FN = ('(e=>{if(!' + HOME_JS + ')return false;const K=' + KNOWN_NOTICE_FN + ',N=' + json.dumps(selector('areas.notice')) + ',own=e.closest(N);if(own)return K(own);'
                  'if(e.matches(' + json.dumps(DIALOG_SURFACES) + '))return false;const inner=Array.from(e.querySelectorAll(N));return inner.length>0&&inner.every(K)})')
# 风险提示与记录器要排除的区域：(候选人区域（会话列表、会话区、右侧面板）的 CSS, 首页常驻公告的判断函数)。
risk_exclude = (selector('areas.candidate'), HOME_NOTICE_FN)
LOGIN_PATHS = ('/account/login', '/login', '/passport', '/signin')
LOGIN_LABELS = {'扫码登录', '密码登录', '短信登录', '验证码登录', '登录/注册'}
# 被挤下线、登录失效的提示（真实字样尚未见到，按同类网站常见说法；看不懂的弹窗另由 unknown_dialog 页面级暂停兜底）。
KICKED_NOTICES = ('其他设备登录', '其他地方登录', '异地登录', '挤下线', '登录已失效', '登录失效', '登录已过期', '请重新登录')
NAV = re.compile(r'(首页|沟通|找人|职位)(?:\s*\d+)?')

# 11-29 审阅修复 A1b（BOSS 11-28 被警告后）：猎聘真实风控弹窗字样没见过。弹窗、提示框里出现下面任何一个词都按风险提示即停，
# 一律按硬风控（冷静期照算、只能管理员恢复）；候选人区域照旧排除，候选人消息和简历里的这些词不算。词表只能加、不能减。
# 模态弹窗（DIALOG_SURFACES）不限字数（A1c：通用脚本的 200 字限制会放过长弹窗）。
EXTRA_RISK_WORDS = ('安全验证', '安全风险', '风险', '异常', '警告', '频繁', '冻结', '下线', '限制', '违规', '封禁', '封号', '外挂', '第三方', '处罚', '停用', '禁用', '申诉', '扣除')
access.register_platform_risk(host_pattern, EXTRA_RISK_WORDS, DIALOG_SURFACES)
ALL_RISK_WORDS = (*access.RISK_NOTICES, *(w for w in EXTRA_RISK_WORDS if w not in access.RISK_NOTICES))
RISK_NOTICE_JS = access.risk_notice_script(risk_exclude, host_pattern)
RISK_FLASH_JS, RISK_RECORDER_JS = access.risk_scripts(host_pattern, risk_exclude)
# 弹窗与整页兜底：最外层的可见模态弹窗里，含被挤下线字样的记为 login_notice，其余第一个的标题记为 unknown_dialog；
# 标题只取 .ant-modal-title（areas.dialog_title，截到 40 字），没有标题记固定文字 UNKNOWN_DIALOG_TEXT，不取弹窗正文（11-29 Task 7 裁定：标题会进暂停原因、待办和日志）。
# 提示框里的被挤下线字样同样记 login_notice；不在公告区域、也不在候选人区域（会话列表、会话区、右侧面板，Task 9 A6）里的可见文本节点里的风险词记为 risk_suspect（只作兜底提醒）。
# 不用“整页 innerText 去掉公告 innerText”：Chromium 里公告在整页文字中的换行、空白和它自身的 innerText 可能不同，切不掉就把公告当成兜底提醒（Task 7 裁定）。
UNKNOWN_DIALOG_TEXT = '未识别的弹窗'
# 首页公告位置上不是登记原文、又不含风险词的文字（审阅修复 A2）：固定文字，不取页面原文。
UNKNOWN_NOTICE_TEXT = '首页公告位置出现未识别的提示'
# 弹窗标题的固定界面用词表（11-29 终审 Minor 10）：标题按空白和常见分隔符切开后每段都在表里才原样记下，否则记 UNKNOWN_DIALOG_TEXT。
# 11-29 审阅修复 A1b：带可疑词的标题（风险提示、账号异常、警告、下线通知、安全验证）不在表里：它们走风险即停，不是“看得懂的标题”。
DIALOG_TITLES = frozenset(('提示', '温馨提示', '系统提示', '友情提示', '操作提示', '重要提示', '提醒', '通知', '系统通知', '公告', '系统公告', '平台公告',
                           '系统', '验证', '登录', '登录提示', '确认', '账号提示', '注意'))
assert not any(w in t for t in DIALOG_TITLES for w in ALL_RISK_WORDS)
DIALOG_SPLIT = re.compile(r'[\s·|｜:：\-—]+')
STATE_JS = (r"""(()=>{const none={unknown_dialog:null,login_notice:false,risk_suspect:null};if(window!==window.top)return none;
 const risk=/__WORDS__/,kick=/__KICK__/,vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const DLG=__DLG__,EX=__EX__,TITLE=__TITLE__,NOTICE=__NOTICE__,SURF=__SURF__,HOME=__HOME__,skipNotice=__NOTICEFN__,known=__KNOWN__;let unknown=null,login=false;
 for(const e of document.querySelectorAll(DLG)){if(!vis(e)||e.closest(EX)||skipNotice(e))continue;const up=e.parentElement&&e.parentElement.closest(DLG);if(up&&vis(up))continue;
  const t=(e.innerText||'').trim();if(kick.test(t)){login=true;continue}
  if(unknown===null){const h=Array.from(e.querySelectorAll(TITLE)).filter(vis).map(x=>(x.innerText||'').trim()).find(Boolean);
   unknown=h?h.slice(0,40):__UNKNOWN__}}
 if(unknown===null&&HOME)for(const n of document.querySelectorAll(NOTICE)){if(vis(n)&&!n.closest(EX)&&!known(n)){unknown=__UNKNOWNNOTICE__;break}}
 if(!login)for(const e of document.querySelectorAll(SURF)){if(!vis(e)||e.closest(EX)||e.querySelector(EX)||skipNotice(e))continue;const t=(e.innerText||'').trim();if(t.length<=200&&kick.test(t)){login=true;break}}
 const parts=[],skip=/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/;
 const walk=n=>{for(const c of Array.from(n.childNodes||n.children||[])){if(c.nodeType===3){parts.push(c.textContent!=null?c.textContent:(c.text||''));continue}
  if(c.nodeType!==1||skip.test(c.tagName)||c.matches(EX)||(HOME&&c.matches(NOTICE)&&known(c))||!vis(c))continue;walk(c)}};
 if(document.body)walk(document.body);
 const m=parts.join('').match(risk);return {unknown_dialog:unknown,login_notice:login,risk_suspect:m?m[0]:null};})()"""
            .replace('__WORDS__', '|'.join(access.RISK_NOTICES)).replace('__KICK__', '|'.join(KICKED_NOTICES))
            .replace('__DLG__', json.dumps(selector('areas.dialogs'))).replace('__EX__', json.dumps(risk_exclude[0]))
            .replace('__HOME__', HOME_JS).replace('__NOTICEFN__', HOME_NOTICE_FN).replace('__KNOWN__', KNOWN_NOTICE_FN)
            .replace('__UNKNOWNNOTICE__', json.dumps(UNKNOWN_NOTICE_TEXT))
            .replace('__TITLE__', json.dumps(selector('areas.dialog_title'))).replace('__NOTICE__', json.dumps(selector('areas.notice')))
            .replace('__SURF__', json.dumps(access.RISK_SURFACES)).replace('__UNKNOWN__', json.dumps(UNKNOWN_DIALOG_TEXT)))


def _raw(obs):
    return obs if isinstance(obs, dict) else (getattr(obs, 'raw', None) or {})


def is_url(url):
    host = urlparse(url or '').hostname or ''
    return host == 'liepin.com' or host.endswith('.liepin.com')


def login_required(obs):
    """登录页网址（/account/login、passport 子域等）或登录特征（登录标签、密码框），加上被挤下线的提示。"""
    if not is_url(obs.url): return False
    parsed = urlparse(obs.url)
    elements = getattr(obs, 'elements', None) or []
    labels = {(getattr(e, 'label', '') or '').strip() for e in elements}
    return ((parsed.hostname or '').startswith('passport.') or any(t in parsed.path.lower() for t in LOGIN_PATHS)
            or bool(labels & LOGIN_LABELS) or any((getattr(e, 'raw', None) or {}).get('type') == 'password' for e in elements)
            or bool(_raw(obs).get('login_notice')))


def verification_required(obs):
    """只管验证码这类要人工完成的校验（raw challenge）；风险提示由 risk_notice 判断。"""
    return bool(_raw(obs).get('challenge'))


def state_risk(state):
    """一次只读检查里的风险提示 (词, 来源)，同 access.state_risk；另把弹窗标题里的可疑词也算上（审阅修复 A1b：页面脚本因别的规则没认出来时兜底，来源记 surface）。"""
    state = state if isinstance(state, dict) else {}
    word, source = access.state_risk(state)
    if word: return word, source
    title = str(state.get('unknown_dialog') or '')
    word = access.pick_risk(*(w for w in ALL_RISK_WORDS if w in title))
    return (word, 'surface') if word else (None, None)


def risk_notice(obs):
    """弹窗、提示框里命中的风险提示（当场看到或记录器取出，硬风控优先）；常驻公告与候选人区域已在页面脚本里排除。"""
    return state_risk(_raw(obs))[0]


def risk_source(obs):
    return state_risk(_raw(obs))[1]


def risk_suspect(obs):
    """去掉常驻公告后的整页文字里有风险词、提示位置却没命中时返回该词，只作兜底提醒，不暂停。"""
    if risk_notice(obs): return None
    word = _raw(obs).get('risk_suspect')
    return word if word in access.RISK_NOTICES else None


def unknown_dialog(obs) -> str | None:
    """看不懂的模态弹窗的标题：不是风险提示（走即停）、不是被挤下线（走登录等待）时返回，交给执行器按页面级问题暂停；没有返回 None。"""
    raw = _raw(obs)
    if state_risk(raw)[0] or raw.get('login_notice'): return None
    if not isinstance(obs, dict) and login_required(obs): return None
    title = raw.get('unknown_dialog')
    if not title: return None
    if title == UNKNOWN_NOTICE_TEXT: return title
    # 标题会进暂停原因、待办和日志：只有全由固定界面用词组成时才用，其他一律固定文字（11-29 终审 Minor 10：redact 隐不掉没有称呼的人名）。
    words = [w for w in DIALOG_SPLIT.split(str(title).strip()[:40]) if w]
    return ' '.join(words) if words and all(w in DIALOG_TITLES for w in words) else UNKNOWN_DIALOG_TEXT


def access_ready(obs):
    return (is_url(obs.url) and not login_required(obs) and not verification_required(obs) and not risk_notice(obs) and not unknown_dialog(obs)
            and any(NAV.fullmatch((getattr(e, 'label', '') or '').strip()) for e in (getattr(obs, 'elements', None) or [])))


can_recover_login = access.can_recover_login
