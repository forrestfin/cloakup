"""Loopback-only web workbench, backed by the existing browser/recipe engine.

HTTP threads dispatch to one asyncio loop. Only one browser/compile job runs at a
 time; state lives under runs/workbench, while recipes remain ordinary YAML.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import copy
import csv
import io
import json
import logging
import os
import re
import secrets
import signal
import threading
import time
import traceback
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from .answering import ANSWER_ORDER, ANSWER_POLICY_VERSION
from .conversation_semantics import jd_review
from .account_execution import AccountExecution, BOSS_ENV
from .agent import WebAgent
from .browser import BrowserSession
from .client import ModelClient, default_model
from .compile import compile_trace
from .config import AgentConfig, BrowserConfig, PacingConfig
from .llm import LLM
from .recipe import Recipe, RecipeError
from .runner import RecipeRunner
from .sourcing import CaseStore, SourcingError, classify, note_untyped, page_level
from .boss_selectors import inject
from .boss import read_job, prepare_plan, validate_job_url
from .boss_contact import run_first_contact, valid_message
from .boss_recommend import open_list as read_recommendations, run_recommend_review
from .autopilot import run_autopilot
from .job_config import view_config, save_config, locked_tasks
from .facts import draft_anonymous_job
from . import account_incident
from .access import ACCESS_NOTICES, access_notice, boss_login_required, boss_verification_required, can_recover_login, boss_risk_notice, boss_risk_source, boss_risk_suspect, PlatformRiskNotice, risk_level, risk_record_level, risk_cooldown_until, cooldown_end, cooldown_text, note_hard_risk
from .agent_workspace import StartBlocked, task_platform
from .attention import AttentionStore, FAILURE_MARKS, sourcing_overview, release_waiting, risk_unacknowledged
from .autonomy import day_key
from .storage import Database
from .platform import TaskStore, preflight, environment_signature, run_task
from .sourcing_platform import adapter_for, adapter_of, busy_on, display_for, has_adapter, registered, window_args
from .pacing import jitter

BROWSER_LICENSE_RETRIES = 3

ASSETS = Path(__file__).with_name("web")
ACTIVE = {"queued", "running", "pausing", "paused", "waiting", "compiling", "cancelling", "closing"}
BOSS_MODES = ("browser_open", "login", "boss_bind", "boss_contact", "boss_recommend", "boss_autopilot", "boss_errand")
# 11-29 猎聘第 2 批：每个平台一个账号执行器，模式按平台登记（平台适配须已注册才可用）。
ACCOUNT_RUNNER_MODES = {'boss': 'boss_autopilot', 'liepin': 'liepin_autopilot'}
# 11-29 猎聘第 2 批 Task 9b 裁定 R3：BOSS 以外平台直接运行的浏览器代办（只做读取类代办，没有该平台执行器时由登记请求带起）；BOSS 仍是 boss_errand。
ERRAND_MODES = {'liepin': 'liepin_errand'}
# 12-06：只做岗位维护代办的直接运行（不受执行时段限制，见 browser_errands.MAINTENANCE_KINDS）。
MAINTENANCE_RUN_MODES = ('boss_errand', *ERRAND_MODES.values())
# 寻访场景登记了、页面适配没注册的平台：任务与岗位照常保存，启动按原文拒绝。
UNREGISTERED_SCENARIO = '该寻访场景的页面动作尚未接入，任务与岗位已按场景保存'
BOOK_SCHEMA = {"type": "object", "required": ["books"], "properties": {"books": {
    "type": "array", "items": {"type": "object", "required": ["title", "price", "in_stock"],
    "properties": {"title": {"type": "string"}, "price": {"type": "string"},
                   "in_stock": {"type": ["integer", "null"]}}}}}}
BOOK_TASK = "在 books.toscrape.com 打开 {{category}} 分类，逐本查看前 {{max_items}} 本书，记录书名、价格和库存数量。"


# 执行器看护：执行器因未预料的异常退出后，系统有上限地自动重启（重启后的第一轮是只读恢复轮次，不重发任何消息）。
# 第 1～4 次重启前约等 2、5、15、30 分钟；连续 4 次重启后仍出错、或当天已自动重启 6 次，就停下交给管理员。
RESTART_BACKOFF_SECONDS = (120, 300, 900, 1800)
RESTART_MAX_DAILY = 6
RESTART_HEALTHY_SECONDS = 1800  # 执行器连续正常运行这么久后，连续失败次数清零
RESTART_PREFLIGHT_WAIT_SECONDS = 300  # 自动重启前等环境检查出结果的上限；超时按一次重启失败计
# 服务重启后的自动恢复：环境检查没通过时最多再试 3 次，间隔约 2、5、10 分钟。
RESUME_RETRY_SECONDS = (120, 300, 600)
# 11-28 第二批 A：代码更新后自动验收与发布。只换了执行代码、内容不变时由系统走草案 → 完整隔离验收 → 发布 → 环境快速测试 → 恢复任务。
# 同一份执行代码（运行时签名）每个任务最多自动尝试 2 次；场景失败不再重试；验收等待和失败后再试都有上限。
AUTO_RELEASE_REASON = 'auto_release_after_code_change'
AUTO_RELEASE_MAX_ATTEMPTS = 2
AUTO_RELEASE_TEST_WAIT_SECONDS = 2400  # 完整隔离验收的等待上限；超时中断这次验收，按一次失败计
AUTO_RELEASE_RETRY_SECONDS = 300  # 中途出错（不是场景失败）后约 5 分钟再试一次
AUTO_RELEASE_STAGES = {'draft': '建草案', 'validate': '完整隔离验收', 'publish': '发布', 'environment': '环境快速测试', 'resume': '恢复任务'}
# 出错信息带这些字样的执行器异常要人处理，不自动重启：attention 生成“任务异常”待办用的 FAILURE_MARKS，
# 加上 autopilot 判为页面级问题（登录、平台校验／验证、频繁、账号异常）的字样。
RESTART_BLOCKED_MARKS = (*FAILURE_MARKS, '校验', '验证', '过于频繁', '账号存在异常')
# 卡住诊断：沟通列表行数、可见行数与“全部”筛选入口的结构（只读，不含候选人原文以外的操作）。
MENU_PROBE_JS = inject('''(()=>({row_nodes:document.querySelectorAll('@@chat.row_raw@@').length,visible_rows:Array.from(document.querySelectorAll('@@chat.row_raw@@')).filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0}).length,filters:Array.from(document.querySelectorAll('*')).filter(e=>!e.children.length&&(e.innerText||'').trim()==='全部').slice(0,12).map(e=>({tag:e.tagName,cls:e.className,parent:e.parentElement?.className,grand:e.parentElement?.parentElement?.className,labels:(e.parentElement?.innerText||'').slice(0,80)}))}))()''')
RESTART_BLOCKED_SELECTION = ('login_required', 'verification_required', 'draft_present', 'existing_draft')
# 带类型的页面级错误里，管理员处理好后系统可只读确认并恢复的原因码（与 selection_recovery.PAGE_PROBLEMS 一致）；风险提示、页面换了不在内。
# unknown_dialog：猎聘看不懂的模态弹窗（11-29 第 2 批 Task 7 修正轮 1）。同样标在成员记录上（待办据此说明），但只能管理员恢复：
# 暂停期间的只读检查、看护都不恢复它（11-29 审阅修复 A1a，selection_recovery.admin_only_pause）。
# tab_unreadable（12-13 Fix round 3）：开工时猎聘的找人页、简历详情标签页读不出来，标签页留着，暂停期间的只读检查读得出来、页面正常后自动恢复。
PAGE_PROBLEM_CODES = ('login_required', 'verification_required', 'draft_present', 'unknown_dialog', 'tab_unreadable', 'page_blank')
# 系统发起的恢复：恢复后第一轮只读（11-28 第二批 B 加上页面问题处理好后的 page_recovered）。
READONLY_RESUME_REASONS = ('auto_restart_after_error', AUTO_RELEASE_REASON, 'page_recovered')
# 12-04：执行浏览器在空闲时断开（Mac 睡眠等）后的自动重启：没有进行中的操作，不在上面，重启后照常收件回复。
RESTART_BROWSER_CLOSED = 'auto_restart_browser_closed'
# CloakBrowser 授权服务器连不上（退出码 78）时的报错文字片段（cloakbrowser.license._LICENSE_EXIT_MESSAGES[78]）。
LICENSE_UNREACHABLE = "couldn't verify your license"


def restart_delay(attempt):
    """第 attempt+1 次自动重启前等多久（秒）；在设定值附近抖动，有上下限。"""
    return jitter(RESTART_BACKOFF_SECONDS[min(attempt, len(RESTART_BACKOFF_SECONDS) - 1)])


async def backoff_sleep(seconds):
    await asyncio.sleep(jitter(seconds))


def auto_restart_enabled():
    """CLOAKUP_AUTO_RESUME=0 时系统不自动重启执行器（与服务重启后的自动恢复同一个开关）。"""
    return os.environ.get('CLOAKUP_AUTO_RESUME', '1') != '0'


RISK_UNACKNOWLEDGED='平台出现风险提示或账号异常后管理员还没有恢复过这个任务，系统不会自动恢复；请管理员在执行浏览器查看账号状态后在任务页点继续'


# 12-02 终审：平台风险提示让首聊级别退回第 1 级时写的事件（daily_report.EVENT_RULES 归“首聊额度调整”的 reset）。
LEVEL_RESET_EVENT='{label}首聊额度因平台风险提示退回每天 {daily} 个（第 1 档）；不需要处理'
ADMIN_ONLY_PAUSE='页面上出现过未识别的弹窗，这次暂停只能由管理员恢复，系统不会自动恢复；请管理员在执行浏览器查看页面和账号状态后在任务页点继续'


def restart_blocked(reason):
    """这个暂停原因是否不允许系统自动重启。只有“执行器出错”（executor_error:<类型>）可以重启；
    管理员暂停／停止、平台风险提示（platform_risk_notice）、服务重启、会话选择阻塞、已到重启上限等一律不行。"""
    return not str(reason or '').startswith('executor_error:')


def awaiting_system(member):
    """暂停中、正等系统自己拉起的任务：执行器出错待重启、页面自愈、页面问题检查、服务重启后恢复，
    以及等代码更新后自动发布的（release_waiting，11-28 二批终审：不算进来的话发布后会被系统恢复）。"""
    from .selection_recovery import page_blocked,page_problem
    last=(member.get('history') or [{}])[-1]
    return (member['status']=='paused' and last.get('actor')=='system'
            and (not restart_blocked(last.get('reason')) or bool(page_blocked(member) or page_problem(member)) or release_waiting(member) or last.get('reason')=='service_restart'))


def error_needs_admin(exc):
    """执行器异常是否属于登录失效、平台验证、未发送草稿、授权或凭据问题：这些重启解决不了，只能等管理员。"""
    # 12-04：连不上授权服务器（CloakBrowser 退出码 78）是暂时的网络问题，按执行器出错有上限、带退避地自动重启；授权无效、席位用满仍等管理员。
    if type(exc).__name__ == 'CloakBrowserLicenseError': return LICENSE_UNREACHABLE not in str(exc)
    if isinstance(exc, (StartBlocked, PlatformRiskNotice)): return True
    if (getattr(exc, 'reason', None) or (getattr(exc, 'diagnostics', None) or {}).get('reason')) in RESTART_BLOCKED_SELECTION: return True
    # 11-28 第三批 E：带类型的错误按类型（页面级要人处理、单条级可重启）；没有类型的按 RESTART_BLOCKED_MARKS 兜底并记过渡日志。
    return page_level(exc, RESTART_BLOCKED_MARKS, 'workbench.watchdog')


def page_problem_of(exc):
    """11-28 第二批 B：要管理员处理的执行器异常里，属于页面问题（登录失效、平台验证、输入框有未发送文字）的原因码，
    管理员在执行浏览器处理好后系统可只读确认并恢复；授权、凭据、风险提示、浏览器已关闭等返回 None（仍只能管理员恢复）。"""
    if type(exc).__name__ == 'CloakBrowserLicenseError' or isinstance(exc, (StartBlocked, PlatformRiskNotice)): return None
    code = getattr(exc, 'reason', None) or (getattr(exc, 'diagnostics', None) or {}).get('reason')
    if code in RESTART_BLOCKED_SELECTION: return 'draft_present' if code == 'existing_draft' else code
    level, typed = classify(exc)
    if level: return typed if level == 'page' and typed in PAGE_PROBLEM_CODES else None
    # 没有类型的旧错误：按原有关键词判断，并记过渡日志。
    text = str(exc)
    problem = (None if any(mark in text for mark in ('过于频繁', '账号存在异常', '未配置', '授权', '凭据', '浏览器已关闭'))
               else 'login_required' if '登录' in text else 'verification_required' if any(mark in text for mark in ('验证码', '校验', '验证'))
               else 'draft_present' if '输入框已有' in text else None)
    note_untyped(exc, 'workbench.page_problem', problem)
    return problem


def _exception_frames(exc):
    # Source locations only: never serialize locals, source text or page data.
    frames=[]
    current=exc
    seen=set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames.extend({'file':Path(f.filename).name,'function':f.name,'line':f.lineno}
                      for f in traceback.extract_tb(current.__traceback__))
        current=current.__cause__
    return frames[-16:]


def _risk_stop_error(notice):
    """因平台风险提示或 BOSS 账号异常结束的运行，写在运行记录上的错误。"""
    if notice in ACCESS_NOTICES:return 'BOSS 账号异常（'+notice+'），任务已暂停；请管理员登录 BOSS 查看账号状态后，在任务页点“继续”'
    return '平台出现风险提示（'+notice+'），任务已暂停，等待管理员处理后手动恢复'


def _carry_risk(member,record):
    """11-28 外挂警告加固 Fix round 2：要给成员记下风险提示 record 时，返回 (实际写入的记录, 是否新记)。
    已有未经管理员确认（risk_unacknowledged）的硬风控记录不被一般风控覆盖（不缩短停首聊的天数）；同一天未确认的同级或更高级记录已在时
    只累计 repeat、保留原 at（待办 key 不变）。其余情况写入新记录。"""
    prior=member.get('platform_risk')
    if not prior or not prior.get('at') or not risk_unacknowledged(member):return record,True
    rank={'access':0,'general':0,'hard':1}
    old,new=rank[risk_record_level(prior)],rank[record.get('level') or risk_level(record.get('text'))]
    if old>new or (old==new and day_key(prior['at'])==day_key(record['at'])):
        kept={**prior,'repeat':prior.get('repeat',0)+1}
        if not record.get('idle'):kept.pop('idle',None)
        return kept,False
    return record,True


def job_platform(job:dict[str,Any])->str|None:
    """运行所属平台：登录／打开浏览器取 params.platform（没有为 boss）；其他 BOSS 模式为 boss；账号执行器按 ACCOUNT_RUNNER_MODES；
    automation_task 取场景登记的平台。页面适配未注册的按 None（与通用网页相同）。"""
    mode=job.get('mode')
    if mode in ('login','browser_open'):platform=(job.get('params') or {}).get('platform') or 'boss'
    elif mode in BOSS_MODES:platform='boss'
    elif mode in ACCOUNT_RUNNER_MODES.values():platform=next(k for k,v in ACCOUNT_RUNNER_MODES.items() if v==mode)
    elif mode in ERRAND_MODES.values():platform=next(k for k,v in ERRAND_MODES.items() if v==mode)
    elif mode=='automation_task':
        from .scenarios import SCENARIOS
        platform=(SCENARIOS.get(job.get('task_snapshot',{}).get('config',{}).get('engine')) or {}).get('platform')
    else:return None
    return platform if platform and has_adapter(platform) else None


def platform_label(platform:str)->str:
    """面向管理员的平台显示名，取自平台适配的 label（BOSS 为“BOSS”）；未注册的平台原样返回平台名。"""
    return (adapter_for(platform).label or platform) if has_adapter(platform) else platform


def platform_flags()->dict:
    """12-01 第 3a 批 Task 7 修正轮 1：页面按服务端适配开关显示平台状态（只读接入、只回复不首聊），不在前端写死平台名单。"""
    return {a.platform:{'label':a.label or a.platform,'writes_enabled':a.writes_enabled,'outreach_enabled':a.writes_enabled and a.outreach_enabled,
                        **({'first_contact_manual':True} if a.writes_enabled and a.outreach_enabled and first_contact_manual(a.platform) else {})} for a in registered()}


def first_contact_manual(platform:str)->bool:
    """12-02 第 3b 批 Task 8：该平台的首聊是否还在人工阶段（系统找人、核对后不点击，交给管理员亲手打招呼）；目前只有猎聘有这个阶段，BOSS 永远是 False。"""
    if platform!='liepin':return False
    from . import liepin_contact
    return not liepin_contact.LIEPIN_FIRST_CONTACT_AUTO


def first_contact_pause(platform,job)->bool:
    """这次执行器出错是不是发生在有级别表的平台（猎聘）的首聊阶段。"""
    from . import outreach_level
    return platform in outreach_level.LEVELS and job.get('autopilot_stage')=='first_contact'


def platform_state(db)->dict:
    """/api/state 的 platforms：platform_flags 的开关，有级别表的平台（猎聘）另带当前首聊级别 outreach_level={level, locked, daily}（12-02 第 3b 批 Task 7）
    和任务每日首聊总额能填的最大值 daily_limit_max（Task 8：最高一级的每天首聊数）；BOSS 没有这两项。"""
    from . import job_quota, liepin_greetings, outreach_level
    flags=platform_flags()
    for platform in outreach_level.LEVELS:
        if platform in flags:flags[platform].update(outreach_level=outreach_level_view(db,platform),daily_limit_max=job_quota.limit_ceiling(platform,0))
    if liepin_greetings.PLATFORM in flags:flags[liepin_greetings.PLATFORM]['common_greetings']=liepin_greetings.common(db)  # 12-26：猎聘的通用首聊语
    return flags


def outreach_level_view(db,platform:str)->dict:
    """该平台当前首聊级别、是否锁定、这一级的每天首聊上限；只读。"""
    from . import outreach_level
    try:locked=bool((db.get(outreach_level.KIND,platform) or {}).get('locked'))
    except FileNotFoundError:locked=False
    return {'level':outreach_level.current(db,platform),'locked':locked,'daily':outreach_level.limits(db,platform).daily}


def runner_task(platform:str,boss_text:str,suffix:str='')->str:
    """账号执行器运行的任务说明：能写也能首聊的平台（BOSS）用原文；只读接入的平台写明只读、只做什么（11-29 第 2 批 Task 9）；
    可写不首聊的平台（12-01 第 3a 批的猎聘）写明只回复、不首聊；12-02 第 3b 批 Task 8：放开首聊的其他平台（猎聘）写明平台名与首聊阶段，BOSS 仍是原文。"""
    if platform=='boss' or not has_adapter(platform):return boss_text
    A=adapter_for(platform)
    if A.writes_enabled and A.outreach_enabled:
        how='首聊在人工阶段（系统找人、逐条核对，不点击，交给管理员亲手打招呼）' if first_contact_manual(platform) else '按首聊级别找人打招呼'
        return f'{platform_label(platform)}账号执行器 · 收件、回复与首聊：回复、跟进与索要简历，{how}'+suffix
    if A.writes_enabled:return f'{platform_label(platform)}账号执行器 · 收件与回复：处理候选人发起的会话，回复、跟进与索要简历，不首聊'+suffix
    return f'{platform_label(platform)}账号执行器 · 只读接入：读取沟通列表、回执与额度'+suffix


def environment_label(platform:str)->str:
    """账号执行环境的显示名（BOSS 为“BOSS · 当前招聘账号”）。"""
    return platform_label(platform)+' · 当前招聘账号'


class ExecutionSlots:
    """11-29 猎聘第 2 批：同一平台同一时间只执行一个运行，不同平台各自执行；通用网页运行（平台 None）与所有平台互斥。
    取代原来的全局执行锁（只有 BOSS 时两者等价）。"""
    def __init__(self):self.held=set();self.cond=asyncio.Condition();self._waking=set()
    def _free(self,key):return None not in self.held and (key not in self.held if key is not None else not self.held)
    async def _notify(self):
        async with self.cond:self.cond.notify_all()
    @contextlib.asynccontextmanager
    async def hold(self,key):
        async with self.cond:
            await self.cond.wait_for(lambda:self._free(key));self.held.add(key)
        try:yield
        finally:
            self.held.discard(key)  # 先同步放开（取消途中也一定放开），再唤醒等待者
            # 唤醒放在独立任务里并 shield：等条件锁时再被取消也照样唤醒，同平台排队的运行不会一直等下去。
            wake=asyncio.ensure_future(self._notify());self._waking.add(wake);wake.add_done_callback(self._waking.discard)
            await asyncio.shield(wake)


STATE_AUDIT_RECENT=100
STATE_RUN_EVENTS=50
STATE_AUDIT_DECISIONS=12
DECISION_AUDIT_KINDS=('harness_decision','program_decision')


def state_run_events(job):
    """11-30：状态里每条运行只带最近 STATE_RUN_EVENTS 条事件（执行器一次运行上百条），events_total 是总数；完整事件在运行记录与导出里。"""
    events=job.get('events') or []
    return {'events':events[-STATE_RUN_EVENTS:],'events_total':len(events)}


def state_audit(case,db=None):
    """11-30 工作台刷新慢：/api/state 每 2.5 秒一次，完整审计记录占了大半（线上单岗位 7325 条、14MB）。状态里每个岗位只带
    最近 STATE_AUDIT_RECENT 条，加上最近 STATE_AUDIT_DECISIONS 条决策（任务概览“持续决策”面板），按原顺序；audit_total 是总条数。
    完整记录仍在库里：审计页导出与 GET /api/cases/<id>/audit 照旧，候选人的“执行依据”按 ?candidate_id= 取。"""
    from . import case_audit
    key=lambda a:a.get('id') or a.get('hash') or id(a)
    recent=case_audit.entries(case,db,last=STATE_AUDIT_RECENT);seen={key(a) for a in recent}
    # 更早的决策都排在最近这些之前：最近 STATE_AUDIT_RECENT 条是全部记录的末尾一段。
    older=[a for a in case_audit.entries(case,db,kinds=DECISION_AUDIT_KINDS,last=STATE_AUDIT_DECISIONS) if key(a) not in seen]
    return {'audit':older+recent,'audit_total':case_audit.count(case,db)}


def member_platform(wb,task_id):
    """任务成员所在平台：按成员的 environment_id 对照登记的适配（旧记录、找不到按 BOSS）。
    11-29 审阅修复 B2：还没有成员记录的新任务按任务自己的平台（任务配置的场景）；没有任务记录、平台不明或没登记适配的仍按 BOSS。"""
    from .account_execution import BOSS_ENV
    from .sourcing_platform import registered
    member=next((m for m in wb.account_execution.members() if m['id']==task_id),None)
    if member is None:
        platform=task_platform(wb.account_execution.db,task_id)
        return platform if platform and has_adapter(platform) else 'boss'
    env=member.get('environment_id',BOSS_ENV);return next((a.platform for a in registered() if a.environment_id==env),'boss')


def task_cooldown(wb,task_id):
    """该任务所在平台的硬风控冷静期结束时刻（没有返回 None）。BOSS 沿用无平台参数的调用。"""
    platform=member_platform(wb,task_id)
    return Workbench.risk_cooldown(wb) if platform=='boss' else Workbench.risk_cooldown(wb,platform=platform)


def platform_cooldown_text(end,platform='boss'):
    """冷静期说明，写明要人工登录哪个平台（11-29 第 2 批 Task 9）；BOSS 与原来逐字相同。"""
    return cooldown_text(end) if platform=='boss' else cooldown_text(end,platform_label(platform))


def platform_members(account,env:str)->list[dict[str,Any]]:
    """该平台环境的任务成员（没有 environment_id 的旧记录按 BOSS）；沿用 members() 的无参调用形状，测试替身照常可用。"""
    from .account_execution import BOSS_ENV
    return [m for m in account.members() if m.get('environment_id',BOSS_ENV)==env]


def nav_path(page):
    """页面此刻的主机和路径，给 page_navigation 日志用：不带参数和片段，路径里带数字的一段整段换成 X（可能是候选人或简历标识）。读不到返回 None。"""
    from urllib.parse import urlparse
    try:u=urlparse(str(getattr(page,'url','') or ''))
    except ValueError:return None
    if not u.hostname:return None
    return u.hostname+re.sub(r'[0-9A-Za-z_~-]*[0-9][0-9A-Za-z_~-]*','X',u.path.rstrip('/') or '/')[:160]


class WebSession(BrowserSession):
    def __init__(self, manager: "Workbench", job: dict[str, Any]):
        # 会话平台：BOSS 模式为 boss；寻访任务取场景登记的平台（页面适配须已注册）；其他（通用网页、未接入的寻访场景）为 None。
        self.platform=job_platform(job)
        super().__init__(BrowserConfig(profile_dir=str(manager.root / (adapter_for(self.platform).profile_dir if self.platform else "profiles/default"))), PacingConfig())
        if job.get('mode') == 'automation_task' and not self.platform:
            self.cfg.profile_dir = str(manager.root / 'profiles/tasks' / job['task_id'])
        self.cfg.headless = os.environ.get('CLOAKUP_HEADLESS') == '1'
        if self.platform:
            self.cfg.extra_args.append('--restore-last-session')
            self.cfg.display=display_for(adapter_for(self.platform))
            self.cfg.extra_args.extend(window_args(adapter_for(self.platform)))
            self.cfg.timezone=adapter_for(self.platform).timezone
        self.manager, self.job = manager, job
        self.instance_id = uuid.uuid4().hex

    async def start(self):
        # 12-09 Windows 去掉 VNC Task 2：平台浏览器启动前校验资料目录和指纹种子不和其他平台共用（复制资料目录会被看成同一台设备）；不通过就不启动，按页面问题暂停。
        if self.platform:
            from .browser_isolation import prepare
            prepare(self.manager.root,self.platform,self.manager.db)
        await super().start()

    def is_sourcing_task(self):
        return self.platform is not None

    # BOSS 专属检查（登录、验证、风险提示、回到沟通页）只认 BOSS；其他已注册寻访平台走各自适配。
    def is_boss_task(self):
        return self.platform=='boss'

    def _env_kw(self):
        """页面操作扣减与检查用会话自己平台的环境（第 2 批 Task 1）；BOSS 不显式传 env，沿用改造前的调用形状。"""
        from .account_execution import _env_kw
        return _env_kw(adapter_of(self).environment_id)

    def _on_new_page(self,page):
        if self.is_sourcing_task():
            self._notes.append(platform_label(self.platform)+' 打开了新标签页，保留当前沟通页；登录检测会核验本任务全部标签页。')
            return
        super()._on_new_page(page)

    async def observe(self, screenshot: bool = True, text_limit: int = 3500):
        # BOSS observations always stay local. Login screens are read without
        # screenshots and held before adapters can act on missing controls.
        # 11-29 第 2 批 Task 9：猎聘等其他寻访平台同样只在本机留截图，登录画面不截。
        local_screenshot=screenshot and self.is_sourcing_task() and self.job.get("mode")!="login"
        if self.is_sourcing_task(): screenshot=False
        obs = await super().observe(screenshot, text_limit)
        if self.is_sourcing_task() and not self.is_boss_task() and self.job.get('mode') not in ('login','browser_open'):
            # 11-29 第 2 批 Task 9（A1）：猎聘的风险提示、登录失效、验证、看不懂的弹窗按猎聘的检查（liepin_access）判断。
            # 风险提示即停（只停猎聘成员）；登录、验证、弹窗按页面级问题报出：执行器停下、只暂停猎聘成员并记页面问题，
            # 管理员处理好后由系统在执行时段内只读复查、自动恢复（与 BOSS 的页面问题暂停相同）。猎聘不在运行里等人登录。
            self.manager.stop_on_risk_notice(self.job,obs)
            self.raise_access_problem(obs)
        elif self.is_boss_task() and self.job.get('mode') not in ('login','browser_open'):
            # 平台风险提示不等它消失：立即暂停任务并结束本次运行。
            self.manager.stop_on_risk_notice(self.job,obs)
            # 12-24 issue #86：登录失效、要求验证不在运行里原地等，按账号异常立即停下，只能管理员恢复；从没登录过的新环境按页面级问题报出。
            code='login_required' if boss_login_required(obs) else 'verification_required' if boss_verification_required(obs) else None
            if code and self.manager.access_problem_stop(self.job,code):raise PlatformRiskNotice(access_notice(code))
            if code:self.raise_access_problem(obs)
        elif self.is_sourcing_task() and obs.raw.get('risk_flash'):
            # 11-28 外挂警告加固 Fix round 1：登录、打开浏览器的观察也会取出一闪提示记录器；不丢弃：交给 platform_risk_stop 记下（有运行中任务就暂停、出待办），
            # 管理员自己的登录／打开浏览器会话不停。11-29 第 2 批 Task 9：猎聘同样记下，只停猎聘上运行中的执行器。
            self.manager.platform_risk_stop(None,obs.raw['risk_flash'],source='flash',platform=self.platform)
        if self.job.get('mode')=='automation_task' and self.job['task_snapshot']['config']['engine']=='web':
            # Authentication screens never enter the model context. Keep the
            # visible browser open while the operator completes the exception.
            while (any(e.raw.get('type')=='password' for e in obs.elements)
                   or obs.raw.get('challenge')
                   or re.search(r'/(login|signin|passport)(?:[/?#]|$)',obs.url,re.I)):
                await self.manager.question(self.job,'reply','请在操作浏览器完成网站登录或验证码，然后在这里提交处理结果。登录画面不会发送给模型。')
                obs = await super().observe(False,text_limit)
        if local_screenshot:
            obs=await super().observe(True,text_limit)
        if obs.screenshot:
            self.manager.atomic_bytes(self.manager.directory(self.job) / "latest.jpg", obs.screenshot)
            self.job["screenshot_at"] = time.time()
        self.job["page"] = {"url": obs.url, "title": obs.title}
        self.manager.persist(self.job)
        return obs

    def raise_access_problem(self, obs):
        """观察到登录失效、平台验证或看不懂的弹窗时按页面级问题抛出（错误类型与 liepin_chat 的同类报错一致），不等人。"""
        access=adapter_of(self).access;label=platform_label(self.platform)
        if access.login_required(obs):
            raise SourcingError(f'{label}登录已失效，请在专用窗口重新登录后继续；未执行任何操作',error_level='page',error_code='login_required')
        if access.verification_required(obs):
            raise SourcingError(f'{label}要求人工完成页面验证，请在执行浏览器处理后继续；未执行任何操作',error_level='page',error_code='verification_required')
        dialog=getattr(access,'unknown_dialog',None)
        title=dialog(obs) if callable(dialog) else None
        if title:
            raise SourcingError(f'{label}页面出现未识别的弹窗「{title}」，系统已停下、不会自行继续（弹窗自己消失后也不会）；未执行任何操作',error_level='page',error_code='unknown_dialog')

    async def _tidy(self, kind, fn):
        """删掉自己刚打、没发出的文字：任务刚暂停也要收拾，否则留下的字恢复后又会暂停任务；管理员接管时不动页面。"""
        if self.job.get('manual_takeover'):raise SourcingError('管理员接管中，未清理输入框')
        if self.job.get('platform_risk_notice'):raise PlatformRiskNotice(self.job['platform_risk_notice']['text'])
        self.manager.event(self.job, "action", f"浏览器操作：{kind}")
        self.spend_page_action(kind,exempt=True)
        return await super()._act(kind, fn)

    async def check_risk_flash(self):
        """跳转、刷新、点菜单离开当前页面前取出一闪提示记录器（只读，不计页面操作预算）。有命中：执行器运行按看到风险提示即停并抛出 PlatformRiskNotice；
        管理员的登录／打开浏览器会话只交给 platform_risk_stop 记下，不停管理员自己的操作。11-29 第 2 批 Task 9：猎聘同样检查（只停猎聘）。"""
        if not self.is_sourcing_task():return
        word=await self.read_risk_flash()
        if not word:return
        if self.job.get('mode') in ('login','browser_open'):
            self.manager.platform_risk_stop(None,word,source='flash',platform=self.platform);return
        self.manager.platform_risk_stop(self.job,word,source='flash')
        raise PlatformRiskNotice(word)

    def spend_page_action(self, kind, *, exempt=False):
        """11-28 第二批 D：BOSS 账号的每次页面操作（点击、输入、跳转刷新、打开会话、程序滚动列表一段）计入账号预算；用完抛 ActionBudgetExhausted。
        隔离合成测试页（data:）不计；管理员登录、打开浏览器和登录后回原页面照常计数但不拦。只读（观察、DOM 读取、风险检查）不经过这里。"""
        account=getattr(self.manager,'account_execution',None)
        if account is None or not self.is_sourcing_task() or str(getattr(self.page,'url','') or '').startswith('data:'):return None
        exempt=exempt or self.job.get('mode') in ('login','browser_open') or getattr(self,'_budget_exempt',False)
        return account.spend_action(kind,exempt=exempt,**self._env_kw())

    def page_budget_headroom(self, need):
        """11-28 二批终审：本小时和今天是否都还剩至少 need 次页面操作；不计预算的会话（非寻访平台、登录、合成测试页）总是够。多步平台写入开始前调用。"""
        account=getattr(self.manager,'account_execution',None)
        if account is None or not self.is_sourcing_task() or self.job.get('mode') in ('login','browser_open') or str(getattr(self.page,'url','') or '').startswith('data:'):return True
        return account.budget_headroom(need,**self._env_kw())

    async def act_exempt(self, kind, fn):
        """11-28 二批终审：收尾一个已经开始的平台动作（例如申请的确认点击）：照常计数，不被页面预算拦下（与发送后的回执滚动相同）。"""
        self._budget_exempt=True
        try:return await self._act(kind, fn)
        finally:self._budget_exempt=False

    def _check_page_budget(self):
        account=getattr(self.manager,'account_execution',None)
        if account is None or not self.is_sourcing_task() or self.job.get('mode') in ('login','browser_open') or getattr(self,'_budget_exempt',False) or str(getattr(self.page,'url','') or '').startswith('data:'):return
        from .account_execution import ActionBudgetExhausted
        state=account.action_budget(**self._env_kw())
        if state['exhausted']:raise ActionBudgetExhausted(state['exhausted'],state['next_at'])

    async def _act(self, kind, fn):
        takeover_before=self.job.get('takeover_epoch',0)
        was_manual=self.job.get('manual_takeover',False)
        await self.manager.checkpoint(self.job)
        if was_manual or takeover_before!=self.job.get('takeover_epoch',0):
            raise SourcingError('管理员接管使当前动作失效，未继续执行旧操作')
        # 11-28 外挂警告加固 Fix round 1：跳转、刷新会换掉隔离环境，一闪提示记录器里没取的词会丢：先只读取一次（不计预算），有命中即停。
        if kind=='navigate':await self.check_risk_flash()
        # 预算先于“任务已暂停”核对：预算用完时抛专门的异常，调用方据此知道是预算而不是暂停。
        self._check_page_budget()
        if self.job.get('account_runner') and self.job.get('active_case_id') and not self.manager.account_execution.can_send(self.job['active_case_id'],budget=not getattr(self,'_budget_exempt',False),**self._env_kw()):
            raise SourcingError('岗位任务已暂停，取消后续页面操作')
        if not self.job.get('account_runner'):
            from .task_policy import window_status,window_status_for
            cfg=self.job.get('task_snapshot',{}).get('config',{})
            schedule=cfg.get('schedule')
            cid=self.job.get('params',{}).get('case_id')
            if not schedule and cid:
                schedule=self.manager.cases.load(cid).get('task_policy',{}).get('schedule')
            # 11-28 警告后降强度：BOSS 上的运行受执行时段上限约束，没有时段设置的也一样；管理员登录、打开浏览器和隔离合成测试页除外。
            # 第 2 批 Task 1：猎聘的运行同样受执行时段上限约束（与 BOSS 相同），按会话自己的平台取。
            if self.is_sourcing_task() and self.job.get('mode') not in ('login','browser_open') and not str(getattr(self.page,'url','') or '').startswith('data:'):
                platform=self.platform;window_status=lambda s,now=None:window_status_for(platform,s,now);schedule=schedule or {'enabled':False}
                if self.job.get('mode') in MAINTENANCE_RUN_MODES:schedule=None  # 12-06：岗位维护的代办运行不等执行时段（冷静期照旧在下面拦）
            if self.is_sourcing_task() and self.job.get('mode') not in ('login','browser_open') and not str(getattr(self.page,'url','') or '').startswith('data:'):
                # 11-29 Fix round 2：运行途中来了硬风控（冷静期开始）：后面的页面动作不再做，这次动作直接拒绝。
                # 说明只取冷静期起止（不带“请人工登录”一句）：这次运行的报错不该被当成登录问题再出一条“任务异常”待办，冷静期另有风险待办。
                # 11-29 第 2 批 Task 9：猎聘按自己平台的冷静期（BOSS 沿用无参调用、原文）。
                check=getattr(self.manager,'risk_cooldown',None);cooling=(check() if self.is_boss_task() else check(platform=self.platform)) if callable(check) else None
                if cooling:
                    from .logbook import log
                    log('state',type='platform_risk_cooldown',step='action_refused',run_id=self.job.get('id'),mode=self.job.get('mode'),kind=kind,actor='system',reason='platform_risk_cooldown',until=cooling)
                    raise SourcingError(f'没有在 {platform_label(self.platform)} 上执行：'+cooldown_text(cooling).split('；')[0]+'；未执行页面操作')
            while schedule and not window_status(schedule)['allowed']:
                state=window_status(schedule)
                self.job.update(autopilot_stage='outside_window',next_check_at=state['next_at'])
                await asyncio.sleep(1)
                await self.manager.checkpoint(self.job)
            if self.job.get('autopilot_stage')=='outside_window':self.job.update(autopilot_stage='running',next_check_at=None)
        self.spend_page_action(kind)
        self.manager.event(self.job, "action", f"浏览器操作：{kind}")
        if kind!='navigate':return await super()._act(kind, fn)
        # 12-07 BOSS 掉登录排查：整页跳转另记跳转前、后页面在哪（只记主机和路径），下次能直接看到页面是不是先被平台带走了。只写日志，不改行为。
        before=nav_path(self.page);completed=False
        try:
            result=await super()._act(kind, fn);completed=True
            return result
        finally:
            from .logbook import log
            log('state',type='page_navigation',run_id=self.job.get('id'),platform=self.platform,stage=self.job.get('autopilot_stage'),
                before=before,after=nav_path(self.page),completed=completed,actor='system',reason='navigate')


class TracedAgent(WebAgent):
    def __init__(self, manager, job, **kwargs):
        from .action_gateway import ActionLedger
        kwargs.setdefault('operation_ledger',ActionLedger(manager.db))
        kwargs.setdefault('operation_scope',{'task_id':job.get('task_id') or job['id'],'run_id':job['id'],'revision':job.get('task_snapshot',{}).get('revision',1)})
        super().__init__(**kwargs)
        self.manager, self.job = manager, job

    def _start_trace(self):
        self._trace = self.manager.directory(self.job) / "trace" / self.job.get("phase", "execution")
        self._trace.mkdir(parents=True, exist_ok=True)

    async def _call_model(self, messages):
        await self.manager.checkpoint(self.job)
        async def planning_ready():
            while any(r.get('task_id')==self.job.get('task_id') and r['status'] in ('queued','running','failed') for r in self.manager.db.list('planning_request')):
                self.job['status']='waiting';self.manager.persist(self.job)
                await asyncio.sleep(1);await self.manager.checkpoint(self.job)
            if self.job['status']=='waiting':self.job['status']='running';self.manager.persist(self.job)
        await planning_ready()
        records=[p for p in self.manager.task_plan_records() if p.get('task_id')==self.job.get('task_id') and not p.get('stale')]
        plan_id=records[0]['id'] if records else None
        if hasattr(self,'_active_plan_id') and self._active_plan_id!=plan_id and records:
            self.reference_plan=records[0]['plan']
        self._active_plan_id=plan_id;epoch=self.job.get('takeover_epoch',0);self._decision_epoch=epoch
        self.manager.event(self.job, "thinking", "Harness 正在理解任务与当前页面")
        response = await super()._call_model(messages)
        await self.manager.checkpoint(self.job)
        await planning_ready()
        latest=[p for p in self.manager.task_plan_records() if p.get('task_id')==self.job.get('task_id') and not p.get('stale')]
        response.invalidated=epoch!=self.job.get('takeover_epoch',0) or plan_id!=(latest[0]['id'] if latest else None)
        text = '\n'.join(b.text for b in response.content if b.type=='text')
        self.manager.db.append(self.job['id'], {'type':'model_response','phase':self.job.get('phase'),'at':time.time(),'text':text,'usage':dict(self.usage)})
        return response

    def _assert_operation_authorized(self):
        from .action_gateway import ActionBlocked
        if self.job.get('pause_requested') or self.job.get('manual_takeover') or self.job['status'] not in ('running','waiting') or self.job.get('takeover_epoch',0)!=getattr(self,'_decision_epoch',0):raise ActionBlocked('任务已暂停或操作权已变化')
        task_id=self.job.get('task_id')
        if task_id and self.job.get('task_snapshot') and self.manager.definitions.get(task_id)['revision']!=self.job['task_snapshot']['revision']:raise ActionBlocked('任务配置已变化')
        latest=next((p for p in self.manager.task_plan_records() if p.get('task_id')==task_id and not p.get('stale')),None)
        if hasattr(self,'_active_plan_id') and self._active_plan_id!=(latest['id'] if latest else None):raise ActionBlocked('任务规划已变化')

    def _record(self, step, event, obs=None):
        super()._record(step, event, obs)
        self.manager.db.append(self.job["id"], {"step":step,"phase":self.job.get("phase"),"at":time.time(),**event})
        if event.get('type')=='harness_decision':
            self.job.setdefault('harness_steps',[]).append({'at':time.time(),'tool':event['tool'],'reason':event['reason'],'harness_trace':event.get('harness_trace'),'phase':self.job.get('phase')})
            self.manager.event(self.job,'decision','Harness选择：'+event['tool']+' · '+event['reason'])
        if event.get('type') in ('action','receipt_unknown') and self.job.get('harness_steps'):
            self.job['harness_steps'][-1].update(result=event.get('result'),error=event.get('error',event['type']=='receipt_unknown'))
            self.manager.persist(self.job)
        if event.get('type')=='harness_plan':
            self.job['harness_reference_plan']=event['plan'];self.manager.persist(self.job)
        if event.get("type") == "action":
            self.manager.event(self.job, "error" if event.get("error") else "step",
                               event.get("result", event.get("tool", "")))


class TracedRunner(RecipeRunner):
    def __init__(self, manager, job, **kwargs):
        super().__init__(**kwargs)
        self.manager, self.job = manager, job

    async def _step(self, st, scope):
        await self.manager.checkpoint(self.job)
        self.manager.event(self.job, "step", f"{st['id']} · {st.get('intent', st['action'])}")
        return await super()._step(st, scope)


SNAPSHOT_SLOW_SECONDS=5  # 12-10：状态快照超过这么久就记一条分步耗时
SNAPSHOT_TIMING_GAP=600   # 两条分步耗时日志之间至少隔这么久，页面每几秒拉一次，不刷日志
# 12-11：页面每 2.5 秒拉一次完整状态（线上约 10MB、一次 5–7 秒），原先每次从头算。没变化就沿用上一份；有变化也要隔够 SNAPSHOT_MIN_GAP 秒才重算；
# 超过 SNAPSHOT_MAX_AGE 秒无论如何重算（倒计时之类随时间变）。管理员刚点了操作的请求带 fresh，立刻重算。测试默认关掉（tests/conftest.py）。
SNAPSHOT_REUSE=True
SNAPSHOT_MIN_GAP=10
SNAPSHOT_MAX_AGE=60
# 12-12：快照固定在一个专用线程里算。默认线程池最多二十多个线程，每次搬动几十 MB，分配器给每个线程各留一块内存区不还（运行 12 小时占到 2.9GB）。
SNAPSHOT_POOL=concurrent.futures.ThreadPoolExecutor(max_workers=1,thread_name_prefix='cloakup-snapshot')

class Workbench:
    def __init__(self, root: Path):
        self.root = root.resolve()
        from .logbook import configure as configure_logbook
        configure_logbook(self.root)
        self._logged_stage = {}
        self.data = self.root / "runs/workbench"
        self.data.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.answers: dict[str, asyncio.Future] = {}
        self.token = secrets.token_urlsafe(32)
        self.client: ModelClient | None = None
        # 11-29 猎聘第 2 批：每个平台保留一个浏览器会话（BOSS 仍可用 boss_session 读写）。
        self.sessions: dict[str, WebSession] = {}
        self.active_sessions: dict[str, WebSession] = {}  # 正在执行的运行（运行编号 → 会话）
        self.execution_slots = ExecutionSlots()
        self.license_capacity = {'state':'checking','limit':None,'active':None,'checked_at':None}
        self.capacity_refresh = None
        self.monitor_heartbeat = time.time()
        self.service_instance_id = uuid.uuid4().hex
        self.db = Database(self.root)
        # 11-28 第四批 Task 3：读回已自动启用的读取类页面定位替换（撤销：POST /api/selector-overrides/<名字>/revert）。
        try:
            from .boss_selectors import load_overrides
            load_overrides(self.db)
        except Exception as exc:
            logging.getLogger("cloakup").warning("读取页面定位替换记录失败，按原写法运行：%s",exc)
        # 12-12 岗位文档瘦身第 2 批：还放在岗位文档里的审计记录搬进自己的表（可重复执行；对不上不删并生成待办）。先于 CaseStore：它启动时会逐个读岗位。
        __import__('cloakup.case_audit',fromlist=['x']).migrate(self.db,self.root)
        self.cases = CaseStore(self.root, self.db)
        self.account_execution = AccountExecution(self.db)
        self.attention = AttentionStore(self.db, root=self.root)
        self.definitions = TaskStore(self.db)
        self.definitions.import_cases(self.cases.list())
        from .planning_dialogue import PlanningDialogue
        self.planning=PlanningDialogue(self)
        from .agent_workspace import AgentWorkspace
        self.agent_workspace=AgentWorkspace(self)
        # 重启时隔离验收已被标为中断：排队中的岗位加入请求随即结算为失败（生成待办，可重新加入），不停在“验收中”等执行器安全点。
        try:
            from .job_changes import settle as settle_job_changes
            settle_job_changes(self)
        except Exception as exc:
            logging.getLogger("cloakup").warning("重启时结算岗位变更失败：%s",exc)
        # 重启前停在 running 的浏览器代办：标为中断失败（生成待办、可重试），不一直显示“绑定中”。
        try:
            from .browser_errands import settle as settle_errands
            settle_errands(self)
        except Exception as exc:
            logging.getLogger("cloakup").warning("重启时结算浏览器代办失败：%s",exc)
        from .scenario_workspace import ScenarioWorkspace
        self.scenario_workspace=ScenarioWorkspace(self)
        self.preflight_task = None
        self.account_handover_flows = {}  # 12-12 账号交接：平台 → 后台流程
        self.account_handover_rollbacks = set()  # 12-12 账号交接：正在回滚的平台
        self.loop = asyncio.new_event_loop()
        self._closing = False;self._close_lock = threading.Lock()
        stop = self.loop.stop
        def traced_stop():
            # 12-11 issue #3：循环线程无声无息地没了。不是 close() 发起的停止，记下是谁调的。
            if not self._closing:logging.getLogger("cloakup.web").warning("工作台事件循环被意外停止，调用位置：\n%s", "".join(traceback.format_stack(limit=12)))
            stop()
        self.loop.stop = traced_stop
        self.thread = threading.Thread(target=self._run_loop, name="workbench-loop", daemon=True)
        self.thread.start()
        for p in sorted(self.data.glob("*/state.json")):
            try:
                job = json.loads(p.read_text())
                if not re.fullmatch(r"[a-f0-9]{32}", job["id"]):
                    continue
                try:
                    self.db.get('run', job['id'])
                except FileNotFoundError:
                    self.db.put('run', job['id'], job)
            except (OSError, ValueError, KeyError):
                logging.getLogger("cloakup").warning("跳过无法读取的工作台记录 %s", p.name)
        from .action_gateway import ActionLedger
        for job in self.db.list('run'):
            ActionLedger(self.db).recover(job['id'])
            try:
                if job["status"] in ACTIVE:
                    job.update(status="interrupted", error="服务已重启；该次运行中断，请重新运行。", interaction=None)
                    self.persist(job)
                if job.get('browser_kept_open'):
                    # 服务重启后执行浏览器已经没了：不再标“保留”，待办据此不再承诺自动检查（11-28 第二批 B 修正轮 1）。
                    job['browser_kept_open']=False;self.persist(job)
                self.jobs[job["id"]] = job
            except (OSError, ValueError, KeyError):
                logging.getLogger("cloakup").warning("跳过无法读取的数据库记录")
        for report in self.db.list("readiness"):
            if report["status"] == "running":
                report.update(status="interrupted",finished_at=time.time())
                self.db.put("readiness",report["id"],report)
        # 服务重启时，原先在运行的账号任务已经没有执行器了：先如实标成暂停（原因 service_restart），
        # 再由 resume_after_restart 自动核验环境并恢复，不让任务显示“运行”却什么都不做。
        self.restart_resume=[]
        self.hold_legacy_access_pauses()
        self.hold_after_manual_stop()
        for member in self.account_execution.members():
            if member['status']=='running':
                self.restart_resume.append(member['id'])
                self.account_execution.set_task(member['id'],member['case_ids'],'paused',reason='service_restart')
        # 11-28 第二批 A 修正 1：重启前就因“版本变了”暂停、等自动发布的任务（上次流程中途被重启打断，或上一份代码自动验收没过、修好代码又重建）
        # 不在 restart_resume 里：同样交给代码更新后的自动验收发布，每份执行代码的次数上限仍然有效。
        self.release_resume=[m['id'] for m in self.account_execution.members() if release_waiting(m) and not risk_unacknowledged(m)]
        if os.environ.get('CLOAKUP_AUTO_RESUME','1')=='0':self.restart_resume=[];self.release_resume=[]
        # 12-12 账号交接：上次在交接中途停下的，preparing 改回目录、标 aborted；archived 按快照接着写完。
        try:self.resume_account_handovers()
        except Exception as exc:logging.getLogger("cloakup").warning("重启时继续账号交接失败：%s",exc,exc_info=True)
        # 12-12 账号交接 §5.8：全部岗位已重新绑定、交接后的自动验收发布被重启打断（或还没发起）的接着做；这次交接已发布、场景失败或试满的不再发起。
        try:
            for adapter in registered():self.maybe_handover_release(adapter.platform)  # 终审 I-1：按平台（account_handover_current 的文档编号是交接编号，不是平台）
        except Exception as exc:logging.getLogger("cloakup").warning("重启时继续交接后的自动验收发布失败：%s",exc,exc_info=True)

        self.attention_monitor_future=asyncio.run_coroutine_threadsafe(self.monitor_attention(),self.loop)
        self.restart_resume_future=(asyncio.run_coroutine_threadsafe(self.resume_after_restart(),self.loop)
                                    if self.restart_resume else None)
        self.release_resume_future=(asyncio.run_coroutine_threadsafe(self.resume_release_waiting(),self.loop)
                                    if self.release_resume else None)

    def hold_after_manual_stop(self):
        """12-24 issue #86（18:23 人工停机，21:05 外部自动化又启动服务，任务自动恢复）：上次是人工停机（Windows 启动器写 launcher/manual_stop.json），
        运行中和正等系统拉起的任务（两个平台都是）保持暂停，不管谁、用什么方式启动的服务，都等管理员点“继续”。"""
        from .logbook import log
        marker=self.root/'launcher'/'manual_stop.json'
        if not marker.exists():return []
        held=[]
        for member in self.account_execution.members():
            if member['status']!='running' and not awaiting_system(member):continue
            if member.get('auto_restart'):self.account_execution.db.put('account_task',member['id'],{**member,'auto_restart':{**member['auto_restart'],'next_at':None}})
            self.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='manual_stop');held.append(member['id'])
        log('state',type='manual_stop',step='held',task_ids=held,actor='system',reason='manual_stop')
        marker.unlink(missing_ok=True)  # 全部标好才删：中途退出的下次启动接着做
        return held

    async def resume_release_waiting(self,delay=None):
        """服务启动时仍因 release_changed 暂停、等自动发布的任务：稍等后对每个任务发起代码更新后的自动验收发布（request_auto_release 自己核对
        是否真是 release_changed、内容是否不变、这份代码的次数上限；上个进程留下的 running 记录不算在进行，接着做并算一次尝试）。"""
        from .pacing import jitter
        await asyncio.sleep(jitter(30) if delay is None else delay)
        return [tid for tid in self.release_resume if release_waiting(next((m for m in self.account_execution.members() if m['id']==tid),None)) and self.request_auto_release(tid,'service_restart')]

    async def resume_after_restart(self,delay=None):
        """服务重启后恢复原先在运行的任务。

        环境指纹变了（例如更新了执行器代码）就先自动跑一次环境检查；通过后按管理员恢复的同一流程启动。
        环境检查没通过时最多再试 3 次（约 2、5、10 分钟后）；其他失败（如发布版本变了）不重试。
        最终失败时任务保持暂停并写明原因。期间管理员手动改过状态的任务不动。
        """
        from .pacing import jitter
        from .logbook import log
        ids=list(self.restart_resume)
        await asyncio.sleep(jitter(30) if delay is None else delay)
        log('state',type='auto_resume',stage='start',task_ids=ids)
        def still_waiting(tid):
            member=next((m for m in self.account_execution.members() if m['id']==tid),None)
            return member if member and member['status']=='paused' and (member.get('history') or [{}])[-1].get('reason')=='service_restart' and not risk_unacknowledged(member) else None
        # 11-29 审阅修复 B1：环境检查只核验 BOSS 执行器、会打开 BOSS 页面。其他平台的任务不要求它（与 _check_startable 一致）：先各自恢复，
        # 单个失败只标这一个任务；之后只为 BOSS 任务做环境检查。只有其他平台的任务等恢复时不碰 BOSS 页面。
        resumed=[];db=self.account_execution.db;others=[tid for tid in ids if task_platform(db,tid)!='boss'];ids=[tid for tid in ids if tid not in others]
        for tid in others:
            if not still_waiting(tid):continue
            try:
                await self.start_account_task(tid,actor='system',reason='auto_resume_after_restart');resumed.append(tid)
            except asyncio.CancelledError:raise
            except Exception as exc:
                logging.getLogger('cloakup').warning('服务重启后自动恢复任务失败：%s',exc,exc_info=True)
                member=still_waiting(tid)
                if member:self.account_execution.set_task(tid,member['case_ids'],'paused',reason='auto_resume_failed:'+getattr(exc,'code',type(exc).__name__))
                # 12-09：只是执行代码变了（release_changed）时与下面 BOSS 任务一样交给自动验收发布，通过后恢复；
                # 之前这一段只标了原因，猎聘任务每次重建后都要管理员点“继续”才开始验收（当晚三次重建里两次停住）。
                if getattr(exc,'code',None)=='release_changed':self.request_auto_release(tid,'service_restart')
        if others:log('state',type='auto_resume',stage='done',task_ids=resumed,platform='other')
        try:
            if not any(still_waiting(tid) for tid in ids):return resumed
            for attempt,wait in enumerate((None,*RESUME_RETRY_SECONDS)):
                if wait is not None:
                    log('state',type='auto_resume',stage='retry',task_ids=ids,actor='system',reason='environment_check_failed',attempt=attempt,max_attempts=len(RESUME_RETRY_SECONDS),wait_seconds=wait)
                    await backoff_sleep(wait)
                    if not any(still_waiting(tid) for tid in ids):return resumed
                if (self.latest_readiness() or {}).get('executor_current'):break
                await self.test_environment()
                while self.preflight_task and not self.preflight_task.done():await asyncio.sleep(2)
                if (self.latest_readiness() or {}).get('executor_current'):break
            else:
                raise StartBlocked('服务重启后的环境检查未通过，请在执行环境 → 环境检查查看失败项','environment_check_failed')
            for tid in ids:
                if not still_waiting(tid):continue
                await self.start_account_task(tid,actor='system',reason='auto_resume_after_restart')
                resumed.append(tid)
            log('state',type='auto_resume',stage='done',task_ids=resumed)
            return resumed
        except Exception as exc:
            logging.getLogger('cloakup').warning('服务重启后自动恢复任务失败：%s',exc,exc_info=True)
            for tid in ids:
                member=still_waiting(tid)
                if member:self.account_execution.set_task(tid,member['case_ids'],'paused',reason='auto_resume_failed:'+getattr(exc,'code',type(exc).__name__))
            # 只是执行代码变了（release_changed）：由系统自动验收发布，通过后恢复这些任务；内容有不同时照旧交给管理员。
            if getattr(exc,'code',None)=='release_changed':
                for tid in ids:self.request_auto_release(tid,'service_restart')
            return resumed

    def stop_on_risk_notice(self,job,obs):
        """页面出现平台风险提示就立即暂停任务，并抛出 PlatformRiskNotice 结束本次运行。
        11-29 第 2 批 Task 9：按运行所属平台的检查判断（猎聘用 liepin_access，排除首页常驻公告与候选人区域）；BOSS 照旧。"""
        platform=job_platform(job or {}) or 'boss'
        if platform=='boss':notice,source,suspect=boss_risk_notice(obs),boss_risk_source,boss_risk_suspect
        else:
            access=adapter_for(platform).access
            notice,source,suspect=access.risk_notice(obs),access.risk_source,access.risk_suspect
        if notice:
            self.platform_risk_stop(job,notice,source=source(obs))
            raise PlatformRiskNotice(notice)
        suspect=suspect(obs)
        if suspect:self.note_risk_suspect(job,suspect)

    def note_risk_suspect(self,job,phrase):
        """整页文字有风险词但不在平台提示位置上：不暂停，只记日志（只带命中的词，不带候选人文字）并让 attention 出可手动关闭的待办；每个账号每天最多一次。"""
        from .logbook import log
        key=adapter_for(job_platform(job) or 'boss').state_key
        try:prior=self.db.get('platform_risk_suspect',key)
        except FileNotFoundError:prior={}
        if prior.get('day')==day_key():return
        self.db.put('platform_risk_suspect',key,{'id':key,'day':day_key(),'phrase':phrase,'at':time.time(),'run_id':job.get('id')})
        log('state',type='platform_risk_suspect',run_id=job.get('id'),actor='system',reason='risk_phrase_outside_notice',phrase=phrase)

    def access_problem_stop(self,job,code):
        """12-24 issue #86：BOSS 登录失效（login_required）或要求人工验证（verification_required）：与平台风险提示走同一条路，立即停下、只能管理员恢复。
        返回 True 表示已按账号异常停下；其他原因、别的平台、从没登录成功过的环境返回 False，由调用方按原来的页面问题处理。job 为 None：环境检查等没有运行时读到的。"""
        if code not in ACCESS_NOTICES.values() or (job_platform(job or {}) or 'boss')!='boss':return False
        if not account_incident.ever_logged_in(self.account_execution.db):return False
        self.platform_risk_stop(job,access_notice(code),platform='boss');return True

    def hold_legacy_access_pauses(self):
        """启动时：更新前因登录失效、要求验证暂停、原来等系统自动检查的 BOSS 任务，改为只能管理员恢复。上线前的不算次数（account_incident）。"""
        from .selection_recovery import page_problem
        db=self.account_execution.db;held=[]
        for member in platform_members(self.account_execution,BOSS_ENV):
            code=page_problem(member)
            if member['status']!='paused' or code not in ACCESS_NOTICES.values():continue
            if not held and not account_incident.ever_logged_in(db):return []
            member['platform_risk']=_carry_risk(member,{'text':access_notice(code),'at':time.time(),'run_id':None,'level':'access','source':'page_pause'})[0]
            db.put('account_task',member['id'],member);self.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='platform_risk_notice');held.append(member['id'])
        if held:
            account_incident.note(db,'login_required',counted=False)
            from .logbook import log
            log('state',type='account_incident',step='legacy_pause',platform='boss',task_ids=held,actor='system',reason='platform_risk_notice')
        return held

    def incident_round_done(self,platform,started_at):
        """执行器一轮收件正常做完：管理员恢复之后的第一轮，这次账号异常到此结束，开始低速。"""
        if platform!='boss':return None
        from .account_handover import waiting_login
        if waiting_login(self.db,platform):self.note_platform_login_ok(platform)  # 账号交接：没经过登录会话、直接在执行浏览器里登录的，做完一轮就是登录好了
        done=account_incident.close(self.account_execution.db,started_at)
        if not done:return None
        from datetime import datetime
        from .daily_report import report_timezone
        last=datetime.fromtimestamp(done['low_speed_until']-1,report_timezone())
        self.runner_event(None,f'BOSS 账号恢复后第一轮只读核对正常：低速运行到 {last.month}月{last.day}日 24 点，期间不首聊、收件和回复放慢，之后自动恢复正常；请人工登录 BOSS 看一遍来信，以免回复太晚')
        return done

    def platform_risk_stop(self,job,notice,source='surface',platform=None):
        """11-28 第一批 D：平台风险提示（RISK_NOTICES，硬风控另见 HARD_RISK_NOTICES）出现，立即暂停本账号的任务（actor=system，reason=platform_risk_notice）。

        暂停运行中的任务，以及正等系统拉起的暂停任务（执行器出错待重启、页面自愈、服务重启后恢复），它们都不能在风险提示后被系统自己恢复；
        管理员自己暂停的不动。提示记在成员记录 platform_risk 上，管理员恢复当天据此不再首聊（autopilot.risk_notice_holds_outreach）。
        同一次运行重复命中只处理一次；运行记录上的 platform_risk_notice 让本次运行之后的安全点和页面动作都直接停下。
        source：surface＝当场看到，flash＝一闪提示记录器取出。job 为 None（管理员登录会话、诊断读到的）时停 platform（不给按 BOSS）上运行中的账号执行器；没有就只记下。"""
        from .logbook import log
        # 11-28 外挂警告加固 B：记下级别（hard：反自动化类警告，恢复后当天和次日都不首聊；general：只停恢复当天）。
        level=risk_level(notice);hard=level=='hard';access=level=='access'
        # 11-29 猎聘第 2 批 Task 3：没有运行（登录／打开浏览器会话、诊断）时只找读到提示的那个平台的执行器，不再取任意平台的；调用方不给平台按 BOSS。
        if job is None:job=max((j for j in self.jobs.values() if j.get('account_runner') and j.get('status')=='running' and job_platform(j)==(platform or 'boss')),key=lambda j:j.get('created',0),default=None)
        db=self.account_execution.db
        # 11-29 猎聘第 2 批：冷静期、暂停只管本平台；平台取自运行，没有运行时取调用方给的平台，都没有按 BOSS。
        platform=job_platform(job or {}) or platform or 'boss';env=adapter_for(platform).environment_id
        def members():return platform_members(self.account_execution,env)
        incident=None
        if platform=='boss':
            # 12-24 issue #86：BOSS 的登录失效、要求验证、一般风险提示记成一次账号异常（没结束之前是同一次），首聊级别当场退回第 1 级；反自动化警告不算次数。
            incident=account_incident.note(db,ACCESS_NOTICES.get(notice,'platform_risk'),counted=not hard)
            if incident['fresh']:Workbench.reset_outreach_level_for_risk(self,platform,job)
        if hard:
            # 11-28 警告后降强度 Fix round 1：任何一次硬风控都刷新账号级冷静期（任务全部停止、或已因风险提示暂停时同样生效）。
            until=note_hard_risk(db,notice,platform=platform)
            log('state',type='platform_risk_cooldown',step='started',run_id=(job or {}).get('id'),actor='system',reason='platform_risk_notice',notice=notice,source=source,until=until)
            # Fix round 1：后来的硬风控把账号下还没被管理员确认（risk_unacknowledged）的一般风控记录一律升级，恢复后同样当天和次日都不首聊。
            upgraded=[]
            for member in members():
                risk=member.get('platform_risk')
                if not risk or risk_record_level(risk)=='hard' or not risk_unacknowledged(member):continue
                member['platform_risk']={**risk,'level':'hard','upgraded_by':notice,'upgraded_at':time.time()};db.put('account_task',member['id'],member);upgraded.append(member['id'])
            if upgraded:log('state',type='platform_risk_notice',step='upgraded',run_id=(job or {}).get('id'),task_ids=upgraded,actor='system',reason='platform_risk_notice',notice=notice,level='hard',source=source)
        if job is not None and job.get('platform_risk_notice'):
            if hard and job['platform_risk_notice'].get('level')!='hard':job['platform_risk_notice']={**job['platform_risk_notice'],'level':'hard'};self.persist(job)
            return job['platform_risk_notice']
        record={'text':notice,'at':time.time(),'run_id':(job or {}).get('id'),'level':level,'source':source}
        kind='反自动化类警告' if hard else '风险提示'
        check=f'请管理员先人工登录 {platform_label(platform)} 查看账号状态和平台通知' if hard else '请管理员在执行浏览器查看账号状态'
        hold='恢复后今天和明天都不首聊，只收件和回复' if hard else '恢复后今天不再首聊，只收件和回复'
        # 11-28 警告后降强度：硬风控后冷静 3 个自然日，期间任何启动／恢复都被拒绝。
        if hard:check=platform_cooldown_text(risk_cooldown_until(record),platform)+'；冷静期满后，'+check
        if incident and not hard:
            hold='恢复后先只读核对一轮，再低速运行到次日 24 点：期间不首聊、回复变慢，请每天人工登录 BOSS 看一遍来信'
            cooling=cooldown_end(db)
            if cooling:check=platform_cooldown_text(cooling,platform)+'；期满后，'+check
        what=f'平台出现风险提示（{notice}，属于{kind}）'
        if access:
            what=f'BOSS 账号异常：{notice}（第 {incident["count"]} 次）'
            check=check.replace('请管理员在执行浏览器查看账号状态','请管理员在执行浏览器登录 BOSS、查看账号状态和平台通知')
        if job is not None:job.update(platform_risk_notice=record,restart_blocked=True)
        paused=[]
        for member in members():
            if member['status']!='running' and not awaiting_system(member):continue
            member['platform_risk']=_carry_risk(member,record)[0]
            if member.get('auto_restart'):member['auto_restart']={**member['auto_restart'],'next_at':None}
            db.put('account_task',member['id'],member)
            self.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='platform_risk_notice')
            paused.append(member['id'])
        if not paused:
            # 12-02 终审 I3：没有运行中（或等系统拉起）的成员时，成员记录不一定记得下这次提示（任务全部停止时一条都不记），之后启动也就不会回退级别：
            # 有级别表的平台（猎聘）在这里当场把首聊级别退回第 1 级（锁定不动）；BOSS 没有级别，不做。
            Workbench.reset_outreach_level_for_risk(self,platform,job)
            # 11-28 终审：当时没有在运行或等系统拉起的任务（待机保留会话、全部由管理员暂停时的环境检查）：状态不变，给每个没停止的任务记下这次提示，
            # 管理员下次恢复当天同样不首聊；attention 据 platform_risk.idle 出待办，恢复后关闭。
            recorded=[];repeated=[]
            for member in members():
                # 已停止、已完成的任务不会再恢复运行（待办关不掉）；已因风险提示暂停的另有待办。
                if member['status'] in ('stopped','completed') or (member.get('history') or [{}])[-1].get('reason')=='platform_risk_notice':continue
                member['platform_risk'],fresh=_carry_risk(member,{**record,'idle':True})
                if member.get('auto_restart'):member['auto_restart']={**member['auto_restart'],'next_at':None}
                db.put('account_task',member['id'],member);(recorded if fresh else repeated).append(member['id'])
            # Fix round 2：同一天未确认的同级（或更高级）记录已在：只累计 repeat，不改 at（待办 key 不变）、不再记日志。
            if not recorded and job is None:return record
            log('state',type='platform_risk_notice',step='recorded',run_id=record['run_id'],task_ids=recorded,actor='system',reason='platform_risk_notice',notice=notice,level=level,source=source)
            if job is None:return record
            self.event(job,'step',f'{what}，当时没有在运行的任务：系统已记下这次提示并停止本次浏览器操作，任务保持原状态、不会自动恢复；'
                                  f'{check}后再恢复任务，{hold}')
            self.persist(job)
            return record
        log('state',type='platform_risk_notice',step='paused',run_id=record['run_id'],task_ids=paused,actor='system',reason='platform_risk_notice',notice=notice,level=level,source=source)
        if job is None:return record
        self.event(job,'step',f'{what}，系统已立即暂停任务并停止本次执行，不等'+('登录或验证完成' if access else '提示消失')+'、不自动重启；'
                              f'{check}后'+('在任务页点“继续”' if access else '手动恢复任务')+f'，{hold}')
        self.persist(job)
        return record

    def runner_event(self,job,message):
        """看护的事件写到出错的那次运行上；没有给定时写到最近一次账号执行器运行上。"""
        job=job or max((j for j in self.jobs.values() if j.get('account_runner')),key=lambda j:j.get('created',0),default=None)
        if job:self.event(job,'step',message)

    def plan_auto_restart(self,task_id,error=None,*,failure=None,healthy=False,job=None,now=None,browser_closed=None):
        """执行器出错（error：异常类型）或自动重启没成功（failure：原因码）后，给这个任务排下一次自动重启；到上限就停下交给管理员。

        计数存在账号任务成员记录的 auto_restart 上，服务重启后仍在：streak 是连续自动重启次数
        （healthy：出错前已正常运行满 30 分钟，清零），day_count 是当天自动重启次数。
        上次自动重启之后管理员手动恢复过任务：两个计数都清零，系统可以重新开始自动重启。"""
        from .logbook import log
        now=time.time() if now is None else now
        db=self.account_execution.db
        member=next((m for m in self.account_execution.members() if m['id']==task_id),None)
        if not member:return None
        state=dict(member.get('auto_restart') or {})
        if state.get('day')!=day_key(now):state.update(day=day_key(now),day_count=0)
        if healthy:state['streak']=0
        if any(h.get('status')=='running' and h.get('actor')=='admin' and h.get('at',0)>state.get('last_at',0) for h in member.get('history') or []):
            state.update(streak=0,day_count=0,last_at=now)
        error=error or state.get('error') or '未知错误'
        streak,count=state.setdefault('streak',0),state.setdefault('day_count',0)
        limit='streak' if streak>=len(RESTART_BACKOFF_SECONDS) else 'daily' if count>=RESTART_MAX_DAILY else None
        if limit:return self.stop_auto_restart(member,{**state,'error':error,'failure':failure},limit,job=job)
        state.update(next_at=now+restart_delay(streak),error=error,failure=failure,exhausted=None)
        if browser_closed is not None:state['browser_closed']=browser_closed or None  # 12-04：重启没成功再排时（browser_closed=None）沿用上次的判断
        member['auto_restart']=state;db.put('account_task',task_id,member)
        log('state',type='auto_restart',step='scheduled',task_id=task_id,actor='system',reason='auto_restart_after_error',error=error,failure=failure,
            attempt=streak+1,max_attempts=len(RESTART_BACKOFF_SECONDS),day_count=count,day_max=RESTART_MAX_DAILY,next_at=state['next_at'])
        what=f'自动重启没有成功（{failure}）' if failure else '执行浏览器在空闲时已关闭（没有进行中的操作）' if state.get('browser_closed') else f'执行器出错（{error}）'
        then='重新打开浏览器，照常收件和回复' if state.get('browser_closed') else '先只读核对原会话'
        self.runner_event(job,f"{what}，任务已暂停；系统约 {max(1,round((state['next_at']-now)/60))} 分钟后自动重启执行器并{then}"
                              f'（连续第 {streak+1}/{len(RESTART_BACKOFF_SECONDS)} 次，今天已自动重启 {count}/{RESTART_MAX_DAILY} 次），不重发任何消息，暂不需要处理')
        return state

    def stop_auto_restart(self,member,state,limit,*,job=None):
        """到上限（limit：streak 连续次数、daily 当天次数）或重试没有用（limit 为启动被拒绝的原因码，如 release_changed）：
        停止自动重启，任务保持暂停并生成待办。state['error'] 始终是执行器当初抛出的异常类型。"""
        from .logbook import log
        state=dict(state);state.update(next_at=None,exhausted=limit);error=state.get('error') or '未知错误'
        member['auto_restart']=state;self.account_execution.db.put('account_task',member['id'],member)
        self.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='auto_restart_exhausted')
        log('state',type='auto_restart',step='exhausted',task_id=member['id'],actor='system',reason='auto_restart_exhausted',error=error,failure=state.get('failure'),limit=limit,
            streak=state.get('streak',0),day_count=state.get('day_count',0))
        why=(f'连续 {len(RESTART_BACKOFF_SECONDS)} 次自动重启后仍未恢复（{error}）' if limit=='streak' else f'今天已自动重启 {RESTART_MAX_DAILY} 次（{error}）' if limit=='daily'
             else f'执行器当初的错误是 {error}，系统自动重启时被启动前置检查拒绝（{limit}），重试没有用')
        self.runner_event(job,f'执行器出错后已停止自动重启：{why}；任务保持暂停，没有重发任何消息，请管理员查看执行浏览器和错误日志后手动恢复')
        return state

    async def watch_executor(self,now=None):
        """看护：因执行器出错而暂停、已排好自动重启的任务，到点后由系统按管理员恢复的同一流程启动（第一轮只读恢复）。

        管理员动过任务状态（暂停、停止、恢复）或暂停原因不允许自动重启时取消；环境检查中、浏览器被其他操作占用、
        不在任务执行时段时只等待，不算一次。环境检查没通过或启动失败算一次失败，按退避再排或到上限停止。"""
        from .logbook import log
        from .task_policy import window_status_for  # 11-28 警告后降强度：自动重启同样只在执行时段上限内
        db=self.account_execution.db;started=[]
        if not auto_restart_enabled():return started
        def waiting(tid):
            member=next((m for m in self.account_execution.members() if m['id']==tid),None)
            last=((member or {}).get('history') or [{}])[-1]
            # 11-29 审阅修复 A1a：只能管理员恢复的页面问题暂停（看不懂的弹窗）不重启，哪怕记录上留着排好的重启。
            from .selection_recovery import admin_only_pause
            return member if member and member['status']=='paused' and last.get('actor')=='system' and not restart_blocked(last.get('reason')) and not risk_unacknowledged(member) and not admin_only_pause(member) else None
        def count(tid,at):
            fresh=next(m for m in self.account_execution.members() if m['id']==tid);state=dict(fresh.get('auto_restart') or {})
            if state.get('day')!=day_key(at):state.update(day=day_key(at),day_count=0)
            state.update(streak=state.get('streak',0)+1,day_count=state.get('day_count',0)+1,last_at=at)
            fresh['auto_restart']=state;db.put('account_task',tid,fresh)
            log('state',type='auto_restart',step='attempt',task_id=tid,actor='system',reason='auto_restart_after_error',error=state.get('error'),
                attempt=state['streak'],day_count=state['day_count'])
            return state
        for tid in [m['id'] for m in self.account_execution.members()]:
            # 每个任务处理前重新读记录：上一个任务的环境检查期间，管理员可能已经动过这一个。
            member=next((m for m in self.account_execution.members() if m['id']==tid),None)
            if not member:continue
            state=dict(member.get('auto_restart') or {});at=time.time() if now is None else now
            if not state.get('next_at'):continue
            if not waiting(tid):
                last=(member.get('history') or [{}])[-1]
                member['auto_restart']={**state,'next_at':None};db.put('account_task',tid,member)
                log('state',type='auto_restart',step='cancelled',task_id=tid,status=member['status'],actor=last.get('actor'),reason=last.get('reason'))
                continue
            if state['next_at']>at or self.preflight_task and not self.preflight_task.done():continue
            platform=task_platform(db,tid)
            current=busy_on(self,platform)  # 只看本任务平台的运行（其他平台的执行器不挡重启）
            if current and not current.get('account_runner'):continue
            try:schedule=db.get('task',tid)['config'].get('schedule')
            except (FileNotFoundError,KeyError):schedule=None
            if not window_status_for(platform,schedule if schedule else {'enabled':False},at)['allowed']:continue  # 11-30 按平台取执行时段上限
            # 真要重启（或环境检查没通过、算一次失败）时才计数；next_at 留到有结果再清：服务在这一步中途重启时，这次重启仍会被接着做，不会无声停住。
            counted=None
            try:
                # 11-29 审阅修复 B1：环境检查只核验 BOSS 执行器、会用保留的 BOSS 浏览器打开 BOSS 页面：只有 BOSS 任务的重启才做。
                # 其他平台的任务不要求这项检查（与 _check_startable 一致），重启它们不碰 BOSS 页面，也不会因 BOSS 任务在跑而白算一次失败。
                if platform=='boss' and not (self.latest_readiness() or {}).get('executor_current'):
                    await self.test_environment()
                    try:await asyncio.wait_for(self.preflight_finished(),RESTART_PREFLIGHT_WAIT_SECONDS)
                    except asyncio.TimeoutError:
                        raise StartBlocked('自动重启前的环境检查迟迟没有结果','environment_check_timeout') from None
                    if not (self.latest_readiness() or {}).get('executor_current'):
                        raise StartBlocked('自动重启前的环境检查未通过','environment_check_failed')
                if not waiting(tid):continue  # 环境检查期间管理员动过任务：不计数，下一轮按取消处理
                counted=count(tid,at)
                result=await self.start_account_task(tid,actor='system',reason=RESTART_BROWSER_CLOSED if state.get('browser_closed') else 'auto_restart_after_error')
            except Exception as exc:
                code=getattr(exc,'code',type(exc).__name__)
                logging.getLogger('cloakup').warning('执行器自动重启未成功（%s）：%s',code,exc)
                if not waiting(tid):continue
                counted=counted or count(tid,at)
                # 启动被拒绝（发布未验收、版本变化、岗位验收失效等）重试没有用，立即停止；只有环境检查没过／超时按退避再试。
                if isinstance(exc,StartBlocked) and not code.startswith('environment_check_'):
                    self.stop_auto_restart(waiting(tid),{**counted,'failure':code},code)
                    if code=='release_changed':self.request_auto_release(tid,'executor_watch')  # 只换了执行代码：自动验收发布后由那个流程恢复，看护本身不再重试
                else:self.plan_auto_restart(tid,failure=code,now=at)
                continue
            # start_account_task 写过成员记录：按最新记录清掉 next_at，不回写启动前的副本。
            fresh=next(m for m in self.account_execution.members() if m['id']==tid)
            closed=state.get('browser_closed')
            state={**(fresh.get('auto_restart') or {}),'next_at':None,'failure':None,'browser_closed':None}
            fresh['auto_restart']=state;db.put('account_task',tid,fresh)
            log('state',type='auto_restart',step='started',task_id=tid,actor='system',reason='auto_restart_after_error',run_id=result.get('id'),
                attempt=state.get('streak'),day_count=state.get('day_count'))
            self.runner_event(self.jobs.get(result.get('id')),f"{'执行浏览器在空闲时关闭后' if closed else '执行器出错后'}系统已自动重启执行器（连续第 {state.get('streak')}/{len(RESTART_BACKOFF_SECONDS)} 次，今天第 {state.get('day_count')}/{RESTART_MAX_DAILY} 次）；"
                                                             +('浏览器已重新打开，照常收件和回复，回执不明的消息不重发，不需要处理' if closed else '本轮先只读核对原会话，回执不明的消息不重发，不需要处理'))
            started.append(tid)
        return started

    async def preflight_finished(self):
        while self.preflight_task and not self.preflight_task.done():await asyncio.sleep(2)

    def request_auto_release(self,task_id,trigger,*,admin=False):
        """11-28 第二批 A：任务因 release_changed 不能启动时，若只是执行代码变了，就在后台发起自动验收发布；返回流程是否已在进行。

        触发点：服务重启后自动恢复、执行器看护重启、页面自愈恢复前检查、管理员点继续（admin=True，通过后恢复这个任务）。
        不发起：自动恢复已关闭；任务不是 release_changed；内容有任何不同（记 content_changed，照旧交给管理员）；
        这份执行代码已自动发布过、已有场景失败或已试满 2 次（记录在 auto_release 上，服务重启后仍在）。同一任务同时只有一个流程。"""
        from .agent_workspace import assert_release_ready,runtime_only_change,runtime_signature,task_platform
        from .logbook import log
        try:
            if not auto_restart_enabled():return False
            flows=vars(self).setdefault('auto_release_flows',{});running=flows.get(task_id)
            if running and not running.done():
                if admin:vars(self).setdefault('auto_release_admin',{})[task_id]=time.time()
                return True
            try:
                assert_release_ready(self,task_id);return False
            except StartBlocked as exc:
                if exc.code!='release_changed':return False
            sig=runtime_signature(task_platform(self.db,task_id))
            try:record=self.db.get('auto_release',task_id)
            except FileNotFoundError:record={}
            if record.get('runtime')==sig and (record.get('result') in ('published','validation_failed','content_changed','failed') or record.get('attempts',0)>=AUTO_RELEASE_MAX_ATTEMPTS):return False
            reason=runtime_only_change(self,task_id)
            if reason:
                self.db.put('auto_release',task_id,{'id':task_id,'runtime':sig,'attempts':record.get('attempts',0) if record.get('runtime')==sig else 0,
                                                    'result':'content_changed','reason':reason,'trigger':trigger,'updated_at':time.time()})
                log('state',type='auto_release',stage='content_changed',task_id=task_id,actor='system',reason=AUTO_RELEASE_REASON,trigger=trigger,detail=reason)
                self.runner_event(None,f'执行代码更新后任务需要重新验收，但{reason}，系统没有自动验收发布；任务保持暂停，没有操作网站，'
                                       '请管理员在 Agent 工作空间建立草案、完成隔离验收并发布后恢复任务')
                return False
            if admin:vars(self).setdefault('auto_release_admin',{})[task_id]=time.time()
            flows[task_id]=asyncio.create_task(self.auto_release(task_id,trigger))
            return True
        except Exception as exc:
            logging.getLogger('cloakup').warning('发起代码更新后的自动验收发布失败：%s',exc,exc_info=True)
            return False

    async def _await_release_test(self,test_id):
        """等这次隔离验收结束（有上限）；超时中断验收（记为 interrupted，不构成发布依据）并按一次失败计。"""
        worker=self.agent_workspace.workers.get(test_id)
        if worker:
            try:await asyncio.wait_for(asyncio.shield(worker),AUTO_RELEASE_TEST_WAIT_SECONDS)
            except asyncio.TimeoutError:
                worker.cancel();await asyncio.gather(worker,return_exceptions=True)
                raise TimeoutError(f'完整隔离验收超过 {AUTO_RELEASE_TEST_WAIT_SECONDS//60} 分钟没有结果，已中断') from None
        return self.agent_workspace.get_test(test_id)

    async def _auto_release_environment(self):
        """发布后的环境快速测试，与管理员流程相同：已核验就不再跑；没通过用 retry_failed 再跑一次；每次等待有上限。"""
        if (self.latest_readiness() or {}).get('executor_current'):return
        for body in (None,{'retry_failed':True}):
            await self.test_environment(body)
            try:await asyncio.wait_for(self.preflight_finished(),RESTART_PREFLIGHT_WAIT_SECONDS)
            except asyncio.TimeoutError:raise StartBlocked('自动发布后的环境快速测试迟迟没有结果','environment_check_timeout') from None
            if (self.latest_readiness() or {}).get('executor_current'):return
        raise StartBlocked('自动发布后的环境快速测试未通过','environment_check_failed')

    async def auto_release(self,task_id,trigger):
        """代码更新后的自动验收发布（单独的 asyncio 任务，不占看护和待办循环；12-12 起各任务的隔离验收同时进行，发布、环境测试、恢复这几步依次进行）。

        草案按当前生效版本建（与管理员“重新验收”同一入口），草案与生效版本有任何差异就停下；完整隔离验收（mode=validate）与发布走
        start_test／publish 原有校验，门槛与人工发布相同；发布后跑环境快速测试，最后按管理员恢复的同一入口恢复因 release_changed 暂停的任务
        （actor=system，第一轮只读）。管理员暂停／停止、平台风险提示暂停、页面问题暂停的任务不由这里恢复。
        场景失败马上再跑一次完整验收，其他中途出错约 5 分钟后再试，同一份执行代码合计最多 2 次。每步写 logbook（actor=system）和任务事件。"""
        from .agent_workspace import runtime_signature,task_platform,validation_state
        from .logbook import log
        lab=self.agent_workspace;sig=runtime_signature(task_platform(self.db,task_id));record={}
        def save():
            record['updated_at']=time.time();self.db.put('auto_release',task_id,record)
        def note(stage,**fields):
            log('state',type='auto_release',stage=stage,task_id=task_id,actor='system',reason=AUTO_RELEASE_REASON,trigger=trigger,
                attempt=record.get('attempts'),max_attempts=AUTO_RELEASE_MAX_ATTEMPTS,**fields)
        try:
            lock=vars(self).setdefault('auto_release_lock',asyncio.Lock())  # 12-12：只有发布、环境测试、恢复这几步一个一个来；各任务的隔离验收互不相干，同时跑
            try:record.update(self.db.get('auto_release',task_id))
            except FileNotFoundError:pass
            if record.get('runtime')!=sig:record.clear();record.update(id=task_id,runtime=sig,attempts=0)
            try:label=self.definitions.get(task_id)['config'].get('name') or task_id
            except (FileNotFoundError,KeyError):label=task_id
            while record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
                record.update(attempts=record['attempts']+1,result='running',stage='draft',trigger=trigger,error=None,failed_scenarios=[],started_at=time.time());save()
                note('start')
                self.runner_event(None,f"代码更新后系统开始自动验收：任务「{label}」的内容与生效版本一致、只换了执行代码，系统正在建草案并跑完整隔离验收"
                                       f"（第 {record['attempts']}/{AUTO_RELEASE_MAX_ATTEMPTS} 次），通过后自动发布并恢复任务；期间任务保持暂停，不需要处理")
                try:
                    pending=None
                    if not validation_state(self.db,task_id)[2]:  # 上次已发布、卡在环境测试或恢复时，这次直接从环境测试接着做
                        draft=lab.draft(task_id,{})
                        if draft['changes']:
                            reason='按当前代码重建的草案与生效版本不一致（'+'、'.join(sorted({c['path'] for c in draft['changes']}))[:200]+'）'
                            record.update(result='content_changed',reason=reason,attempts=record['attempts']-1,draft_id=draft['id']);save()
                            note('content_changed',detail=reason)
                            self.runner_event(None,f'执行代码更新后任务需要重新验收，但{reason}，系统没有自动验收发布；任务保持暂停，没有操作网站，'
                                                   '请管理员在 Agent 工作空间建立草案、完成隔离验收并发布后恢复任务')
                            return record
                        record.update(stage='validate',draft_id=draft['id']);save()
                        test=lab.start_test(task_id,{'draft_id':draft['id'],'mode':'validate'})
                        record['test_id']=test['id'];save()
                        test=await self._await_release_test(test['id'])
                        failed=[o for o in (test.get('result') or {}).get('outcomes') or [] if not o.get('passed')]
                        if failed:
                            labels={i['case_id']:(i.get('job') or {}).get('label') or i['case_id'] for i in draft['bundle']['sources']}
                            record.update(result='validation_failed',finished_at=time.time(),failed_scenarios=[
                                {'fixture_id':o.get('fixture_id'),'job_label':labels.get(str(o.get('fixture_id')).split(':')[0],''),'scenario':str(o.get('fixture_id')).split(':')[-1],
                                 'expected':o.get('expected_routes'),'actual':o.get('actual_route')} for o in failed]);save()
                            note('validation_failed',test_id=test['id'],failed=[o.get('fixture_id') for o in failed])
                            # 12-11 10:39 FDE交付工程师 salary_boundary：模型偶发判断不一致，手动重跑全部通过。场景失败也先再跑一次完整验收（同一份代码共 2 次），两次都没过才停下。
                            if record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
                                self.runner_event(None,'代码更新后自动验收这次有场景没通过：'+'、'.join(f"岗位「{f['job_label']}」的 {f['scenario']} 场景" for f in record['failed_scenarios'])
                                                       +'；模型判断偶有不一致，系统马上再跑一次完整隔离验收，通过才发布；任务保持暂停，暂不需要处理')
                                continue
                            self.runner_event(None,'代码更新后自动验收未通过：'+'、'.join(f"岗位「{f['job_label']}」的 {f['scenario']} 场景" for f in record['failed_scenarios'])
                                                   +f"没有通过（这份代码已自动验收 {record['attempts']} 次）；系统没有发布、不再重试，任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间查看验收结果，按原流程处理后恢复任务")
                            return record
                        if test.get('status')!='passed':raise RuntimeError(test.get('error') or '隔离验收没有通过（'+str(test.get('status'))+'）')
                        record['stage']='publish';save();pending=(draft,test)
                    async with lock:
                        if pending:
                            draft,test=pending
                            released=lab.publish(task_id,{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
                            record['version_id']=released['version_id'];note('published',test_id=test['id'],version_id=released['version_id'])
                        record['stage']='environment';save()
                        await self._auto_release_environment()
                        record['stage']='resume';save()
                        member=next((m for m in self.account_execution.members() if m['id']==task_id),None)
                        last=((member or {}).get('history') or [{}])[-1];asked=vars(self).get('auto_release_admin',{}).get(task_id)
                        # 管理员点继续触发的：点之后任务状态没再变过、也不是风险提示暂停，就恢复；系统触发的只恢复因 release_changed 暂停的。
                        # 12-24 issue #86：BOSS 的登录失效、验证、风险提示都用 platform_risk_notice 暂停；管理员在看到它之后点的“继续”算数，验收通过就恢复。
                        # 11-28 二批终审：风险提示晚于管理员最后一次恢复（或点继续）的，一律不由这里恢复。
                        wanted=(release_waiting(member) or bool(asked and member and member['status']!='running' and last.get('at',0)<=asked
                                                                   and (last.get('reason')!='platform_risk_notice' or member_platform(self,task_id)=='boss' and asked>(account_incident.current(self.account_execution.db).get('last_seen_at') or 0)))) and not risk_unacknowledged(member,asked)
                        resumed=[]
                        if wanted:
                            await self.start_account_task(task_id,actor='system',reason=AUTO_RELEASE_REASON);resumed.append(task_id)
                        record.update(result='published',stage='done',resumed=resumed,error=None,finished_at=time.time());save()
                        note('done',resumed=resumed)
                        self.runner_event(None,f'代码更新后自动验收通过并已发布：任务「{label}」的完整隔离验收全部通过，系统已发布'
                                               +('并恢复任务，本轮先只读核对原会话，回执不明的消息不重发' if resumed else '；任务保持原状态（管理员暂停、风险提示或页面问题暂停的任务不由这里恢复）')+'，不需要处理')
                        return record
                except asyncio.CancelledError:raise
                except Exception as exc:
                    record.update(error=(str(exc) or type(exc).__name__)[:200],error_type=type(exc).__name__);save()
                    note('error',failed_stage=record.get('stage'),error=record['error'])
                    if record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
                        self.runner_event(None,f"代码更新后自动验收这次没有完成（在{AUTO_RELEASE_STAGES.get(record.get('stage'),record.get('stage'))}出错：{record['error']}），"
                                               f"约 {AUTO_RELEASE_RETRY_SECONDS//60} 分钟后系统再试一次；任务保持暂停，暂不需要处理")
                        await backoff_sleep(AUTO_RELEASE_RETRY_SECONDS)
            record.update(result='failed',finished_at=time.time());save()
            note('failed',failed_stage=record.get('stage'),error=record.get('error'))
            self.runner_event(None,f"代码更新后自动验收未通过：已自动尝试 {record['attempts']} 次仍没有完成（最后一次在{AUTO_RELEASE_STAGES.get(record.get('stage'),record.get('stage'))}出错：{record.get('error')}）；"
                                   '任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间按原流程验收发布后恢复任务')
            return record
        finally:
            vars(self).get('auto_release_admin',{}).pop(task_id,None)

    def rebind_boss_job(self,case_id,body):
        """12-12 账号交接 §5.8：BOSS 岗位在新账号里重新绑定职位。从新账号最近一次读到的职位列表（boss_job_list/boss）里选一个标题与岗位名称全等的职位，
        只换 job.url，不改岗位名称与资料，去掉 needs_rebind；执行器在跑时不改（请等安全点）。全部岗位都绑好后由系统自动验收发布（不恢复任务）。"""
        from . import account_handover as ah
        from .boss_jobs import job_url
        from .browser_errands import latest
        from .logbook import log
        from .sourcing_platform import busy_on
        from .boss_recommend import job_identity
        held=ah.blocker(self.db,'boss',vars(self).get('account_handover_rollbacks') or (),head='岗位没有重新绑定',tail='不重新绑定岗位')
        if held:raise StartBlocked(held,'account_handover_in_progress')  # 12-12 终审复审 N-3：回滚未完成（登录资料已换回旧账号）或交接写库中不绑定
        if busy_on(self,'boss'):raise ValueError('执行器尚未到达安全点，请等待')
        case=self.db.get('case',case_id)  # 安全点之后再读，改的是最新的一份（CaseStore.save 没有按版本号保存，见 Task 7 修正报告）
        if (case.get('platform') or 'boss')!='boss':raise ValueError('猎聘岗位请在“岗位与职位绑定”里重新绑定职位')
        if not case.get('needs_rebind'):raise ValueError('岗位不需要重新绑定')
        eid=body.get('encrypt_id') if isinstance(body,dict) else None
        job=next((j for j in (latest(self.db,'boss') or {}).get('jobs') or [] if isinstance(eid,str) and j.get('encrypt_id')==eid),None)
        if not job:raise ValueError('请先在新账号里刷新职位列表，并从最近一次读取里选择职位')
        if str(job.get('title') or '')!=case['job']['label']:raise ValueError('新账号的职位名称与岗位不同，请新建岗位')
        url=validate_job_url(job_url(eid))
        def same(other):  # 按地址里的岗位标识（encryptId）比，地址写法不同也认得出
            try:return job_identity(other)==eid
            except Exception:return False
        if any(c['id']!=case_id and same(c) for c in ah._platform_cases(self.db,'boss')):raise ValueError('这个职位已绑定到另一个岗位')
        case['job']['url']=url;case.pop('needs_rebind',None)
        self.cases.save(case)  # 经 CaseStore.save 换新版本号：执行器按版本号缓存的 needs_rebind 门槛随之失效
        log('state',type='account_handover',step='rebind',platform='boss',case_id=case_id,actor='admin',reason='admin_rebind',handover_id=(ah.current(self.db,'boss') or {}).get('id'))
        self.maybe_handover_release('boss')
        return {'case_id':case_id,'job_url':url,'summary':'岗位「'+case['job']['label']+'」已在新账号里重新绑定职位；全部岗位绑好后系统自动验收发布，任务不会自动恢复'}

    def maybe_handover_release(self,platform):
        """12-12 账号交接 §5.8：该平台交接已写完库、全部岗位都已重新绑定时，对该平台每个还没带上这次交接编号发布的寻访任务发起交接后的自动验收发布
        （后台 asyncio 任务，一个任务同时只有一个流程；这次交接已发布、场景失败或已试满的不再发起）。可在任意线程调用，流程总在工作台事件循环上起。返回发起的任务编号。"""
        from . import account_handover as ah
        from .agent_workspace import task_platform,task_release_exempt
        from .scenarios import is_sourcing
        try:
            try:running=asyncio.get_running_loop()
            except RuntimeError:running=None
            if running is not self.loop:
                self.loop.call_soon_threadsafe(self.maybe_handover_release,platform);return []
            hid=ah.gate_id(self.db,platform)
            if not hid or ah.rolling_back(self.db,platform) or not ah.all_rebound(self.db,platform):return []  # 12-12 终审复审 N-3：回滚未完成时不发起
            flows=vars(self).setdefault('handover_release_flows',{});started=[]
            members={m['id']:m for m in self.account_execution.members()}
            for definition in self.definitions.list():
                tid=definition['id']
                if not is_sourcing(definition['config'].get('engine')) or task_platform(self.db,tid)!=platform or task_release_exempt(self.db,tid):continue
                if (members.get(tid) or {}).get('status') in ('stopped','completed'):continue
                if flows.get(tid) and not flows[tid].done():continue
                try:
                    if self.db.get('agent_release',tid).get('handover_id')==hid:continue
                except FileNotFoundError:pass
                try:record=self.db.get('handover_release',tid)
                except FileNotFoundError:record={}
                if record.get('handover_id')==hid and record.get('result')=='running' and record.get('attempts',0)>=AUTO_RELEASE_MAX_ATTEMPTS:
                    # 最后一次尝试中途服务重启：记录停在 running、次数已满，没有流程在跑。如实记为失败，attention 生成待办，不让任务一直挡着没人知道。
                    record.update(result='failed',error='服务重启中断了自动验收',finished_at=time.time(),updated_at=time.time());self.db.put('handover_release',tid,record)
                    from .logbook import log
                    log('state',type='account_handover',step='release_failed',platform=platform,task_id=tid,handover_id=hid,actor='system',reason='account_handover',
                        attempt=record.get('attempts'),max_attempts=AUTO_RELEASE_MAX_ATTEMPTS,failed_stage=record.get('stage'),error=record['error'])
                    continue
                if record.get('handover_id')==hid and (record.get('result') in ('published','validation_failed','failed') or record.get('attempts',0)>=AUTO_RELEASE_MAX_ATTEMPTS):continue
                flows[tid]=asyncio.create_task(self.handover_release(tid));started.append(tid)
            return started
        except Exception as exc:
            logging.getLogger('cloakup').warning('发起账号交接后的自动验收发布失败：%s',exc,exc_info=True)
            return []

    async def handover_release(self,task_id):
        """12-12 账号交接 §5.8：全部岗位重新绑定后，系统按生效版本建草案（岗位快照里的 job 换成岗位当前的 job，即新账号的职位地址），
        跑完整隔离验收（mode=validate）并发布，门槛与人工发布相同；发布时记下交接编号（agent_release.handover_id），发布门槛随之放行。
        **不恢复任务**：任务保持暂停，管理员确认新账号正常后自己点继续（“管理员暂停永不自动恢复”不破例）。场景失败马上再跑一次完整验收，
        其他中途出错约 5 分钟后再试，合计最多 AUTO_RELEASE_MAX_ATTEMPTS 次；仍不成功记在 handover_release 上，由 attention 生成 auto_release_failed 待办。
        每步写 logbook（type=account_handover，step=release_…，actor=system）和任务事件。"""
        from . import account_handover as ah
        from .agent_workspace import source,task_platform
        from .logbook import log
        lab=self.agent_workspace;platform=task_platform(self.db,task_id);hid=ah.gate_id(self.db,platform);record={}
        def save():
            record['updated_at']=time.time();self.db.put('handover_release',task_id,record)
        def note(step,**fields):
            log('state',type='account_handover',step='release_'+step,platform=platform,task_id=task_id,handover_id=hid,actor='system',reason='account_handover',
                attempt=record.get('attempts'),max_attempts=AUTO_RELEASE_MAX_ATTEMPTS,**fields)
        try:record.update(self.db.get('handover_release',task_id))
        except FileNotFoundError:pass
        if record.get('handover_id')!=hid:record.clear();record.update(id=task_id,handover_id=hid,attempts=0)
        try:label=self.definitions.get(task_id)['config'].get('name') or task_id
        except (FileNotFoundError,KeyError):label=task_id
        while record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
            if ah.rolling_back(self.db,platform):return record  # 12-12 终审复审 N-3：回滚未完成（登录资料已换回旧账号），不建草案、不发布、不计次数
            record.update(attempts=record['attempts']+1,result='running',stage='draft',error=None,failed_scenarios=[],started_at=time.time());save()
            note('start')
            self.runner_event(None,f"账号交接后系统开始自动验收：任务「{label}」的岗位都已在新账号里重新绑定，系统正在建草案并跑完整隔离验收"
                                   f"（第 {record['attempts']}/{AUTO_RELEASE_MAX_ATTEMPTS} 次），通过后自动发布；任务保持暂停、不会自动恢复，暂不需要处理")
            try:
                if ah.gate_id(self.db,platform)!=hid:raise RuntimeError('交接状态已变化（回滚或又交接了一次）')
                release=lab.bootstrap(task_id);bundle=copy.deepcopy(self.db.get('agent_bundle',release['version_id'])['bundle'])
                for item in bundle['sources']:item['job']=source(self.cases.load(item['case_id']))['job']  # 只换成新账号的职位地址，其余内容与生效版本相同
                draft=lab.draft(task_id,{'bundle':bundle})
                record.update(stage='validate',draft_id=draft['id']);save()
                test=lab.start_test(task_id,{'draft_id':draft['id'],'mode':'validate'})
                record['test_id']=test['id'];save();note('validate',draft_id=draft['id'],test_id=test['id'])
                test=await self._await_release_test(test['id'])
                failed=[o for o in (test.get('result') or {}).get('outcomes') or [] if not o.get('passed')]
                if failed:
                    labels={i['case_id']:(i.get('job') or {}).get('label') or i['case_id'] for i in draft['bundle']['sources']}
                    record.update(result='validation_failed',finished_at=time.time(),failed_scenarios=[
                        {'fixture_id':o.get('fixture_id'),'job_label':labels.get(str(o.get('fixture_id')).split(':')[0],''),'scenario':str(o.get('fixture_id')).split(':')[-1],
                         'expected':o.get('expected_routes'),'actual':o.get('actual_route')} for o in failed]);save()
                    note('validation_failed',test_id=test['id'],failed=[o.get('fixture_id') for o in failed])
                    what='、'.join(f"岗位「{f['job_label']}」的 {f['scenario']} 场景" for f in record['failed_scenarios'])
                    if record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
                        self.runner_event(None,f'账号交接后自动验收这次有场景没通过：{what}；模型判断偶有不一致，系统马上再跑一次完整隔离验收，通过才发布；任务保持暂停，暂不需要处理')
                        continue
                    self.runner_event(None,f"账号交接后自动验收未通过：{what}没有通过（已自动验收 {record['attempts']} 次）；系统没有发布、不再重试，任务保持暂停，没有发送任何消息；"
                                           '请管理员在 Agent 工作空间查看验收结果，验收发布后确认新账号正常再恢复任务')
                    return record
                if test.get('status')!='passed':raise RuntimeError(test.get('error') or '隔离验收没有通过（'+str(test.get('status'))+'）')
                record['stage']='publish';save()
                async with vars(self).setdefault('auto_release_lock',asyncio.Lock()):
                    released=lab.publish(task_id,{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
                record.update(result='published',stage='done',version_id=released['version_id'],finished_at=time.time());save()
                note('published',test_id=test['id'],version_id=released['version_id'])
                self.runner_event(None,f'账号交接后自动验收通过并已发布：任务「{label}」的完整隔离验收全部通过，系统已发布；任务保持暂停、没有自动恢复，'
                                       '请管理员确认新账号正常后在任务页点继续')
                return record
            except asyncio.CancelledError:raise
            except Exception as exc:
                record.update(error=(str(exc) or type(exc).__name__)[:200],error_type=type(exc).__name__);save()
                note('error',failed_stage=record.get('stage'),error=record['error'])
                if record['attempts']<AUTO_RELEASE_MAX_ATTEMPTS:
                    self.runner_event(None,f"账号交接后自动验收这次没有完成（在{AUTO_RELEASE_STAGES.get(record.get('stage'),record.get('stage'))}出错：{record['error']}），"
                                           f"约 {AUTO_RELEASE_RETRY_SECONDS//60} 分钟后系统再试一次；任务保持暂停，暂不需要处理")
                    await backoff_sleep(AUTO_RELEASE_RETRY_SECONDS)
        record.update(result='failed',finished_at=time.time());save()
        note('failed',failed_stage=record.get('stage'),error=record.get('error'))
        self.runner_event(None,f"账号交接后自动验收未通过：已自动尝试 {record['attempts']} 次仍没有完成（最后一次在{AUTO_RELEASE_STAGES.get(record.get('stage'),record.get('stage'))}出错：{record.get('error')}）；"
                               '任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间验收发布后确认新账号正常再恢复任务')
        return record

    async def watch_page_problems(self):
        """11-28 第二批 B（11-26 10:37 登录失效）：执行器因登录失效、平台验证、输入框有未发送文字出错停下后，没有执行器在运行，
        暂停期间的只读检查由这里做（有执行器在运行时由它在安全点做，autopilot.heal_paused_tasks_safely）。
        只在没有任何进行中的任务、执行浏览器还开着时检查；规则、上限与执行器里完全相同（autopilot.recheck_page_problem_pauses）。"""
        from . import autopilot
        from .selection_recovery import blank_paused, recheckable_problem  # 只能管理员恢复的（看不懂的弹窗）不查（11-29 审阅修复 A1a）
        if not auto_restart_enabled():return None
        # 11-29 猎聘第 2 批 Task 9 修正轮 1：每个已登记平台各查各的：该平台没有进行中的运行、该平台的执行浏览器还开着时，
        # 用该平台的会话和该平台执行器的运行记录做只读检查（另一个平台的执行器在跑不挡本平台的检查）。
        result=None
        for A in registered():
            if busy_on(self,A.platform):continue
            members=platform_members(self.account_execution,A.environment_id);blank=A.platform=='boss' and any(blank_paused(m) for m in members)
            if not blank and not any(recheckable_problem(m) for m in members):continue
            session=self.session_for(A.platform)
            job=max((j for j in self.jobs.values() if j.get('account_runner') and job_platform(j)==A.platform),key=lambda j:j.get('created',0),default=None)  # 本平台会话配本平台执行器的运行记录
            if job is None or not self.browser_alive(session):continue
            # 看到平台风险提示时任务已改为风险提示暂停（待办由 attention 生成），这里只是结束这次检查。
            try:
                if blank:await autopilot.recheck_blank_pause(self,job,session)  # 12-24：页面空白暂停，约 2 小时后再看一次
                outcome=await autopilot.recheck_page_problem_pauses(self,job,session)
            except PlatformRiskNotice:outcome=None
            if A.platform=='boss':result=outcome
        return result

    def start_executor_watch(self):
        """看护单独跑一个任务：它要等环境检查，不能占住待办对账、心跳和通知的循环；上一轮没跑完就不再起新的。"""
        async def run():
            try:await self.watch_executor()
            except Exception:logging.getLogger('cloakup').exception('执行器看护出错')
            try:await self.watch_page_problems()
            except Exception:logging.getLogger('cloakup').exception('页面问题暂停检查出错')
        if getattr(self,'executor_watch',None) is None or self.executor_watch.done():self.executor_watch=asyncio.create_task(run())
        return self.executor_watch

    async def monitor_attention(self):
        while True:
            await asyncio.sleep(10)
            self.monitor_heartbeat=time.time()
            self.start_executor_watch()
            if time.time()-(self.license_capacity.get('checked_at') or 0)>60 and (self.capacity_refresh is None or self.capacity_refresh.done()):
                self.capacity_refresh=asyncio.create_task(self.refresh_capacity())
            for jid,task in self.tasks.items():
                if not task.done() and self.jobs[jid].get('account_runner'):
                    self.jobs[jid]['executor_heartbeat_at']=self.monitor_heartbeat
            # 11-28 第三批 F：到点的规划自动重试各开一个任务，不在看护循环里等待。
            try:self.planning.resume_due()
            except Exception:logging.getLogger('cloakup').exception('规划自动重试调度出错')
            # 12-18 管理员：只因本小时页面预算没开始的浏览器代办，到点由系统接着做（有上限，browser_errands.resume_due）。
            try:
                from .browser_errands import resume_due as errands_resume_due
                await errands_resume_due(self)
            except Exception:logging.getLogger('cloakup').exception('浏览器代办到点续做出错')
            try:
                self.attention.reconcile(list(self.jobs.values()),self.cases.list())
                from .task_notifications import tick
                await tick(self)
            except Exception:
                logging.getLogger('cloakup').exception('管理员待办同步失败')
            await self.ensure_daily_reports()
            await self.ensure_platform_reports()

    async def ensure_platform_reports(self):
        """12-07 管理员：每个平台每天一份平台日报（执行时段结束后生成），打开自动发送时用飞书发给管理员。只读本地记录。"""
        from .platform_report import CHECK_INTERVAL, ensure
        if time.time()-getattr(self,'_platform_report_checked_at',0)<CHECK_INTERVAL:return []
        self._platform_report_checked_at=time.time()
        done=[]
        try:done+=await asyncio.to_thread(ensure,self)
        except Exception:logging.getLogger('cloakup').exception('平台日报生成或发送失败')
        # 12-26：打开“日报上传”时把脱敏数据上传到私有仓库；出错只记日志，不影响日报和寻访。
        from .ops_report import ensure as upload
        try:done+=await asyncio.to_thread(upload,self)
        except Exception:logging.getLogger('cloakup').exception('日报上传失败')
        if done:logging.getLogger('cloakup').info('平台日报：%s',', '.join(done))
        return done

    async def ensure_daily_reports(self):
        """次日生成前一天的执行日报；停机错过的日期在恢复运行后补生成。只读本地记录。"""
        from .daily_report import CHECK_INTERVAL, ensure
        if time.time()-getattr(self,'_daily_report_checked_at',0)<CHECK_INTERVAL:return []
        self._daily_report_checked_at=time.time()
        try:
            made=await asyncio.to_thread(ensure,self)
        except Exception:
            logging.getLogger('cloakup').exception('执行日报生成失败')
            return []
        if made:logging.getLogger('cloakup').info('已生成执行日报：%s',', '.join(made))
        return made

    def _run_loop(self):
        try:self.loop.run_forever()
        except BaseException:
            logging.getLogger("cloakup.web").exception("工作台事件循环线程异常退出")
        finally:
            if not self._closing:
                # 12-11 issue #3：HTTP 还在接请求、循环已经没了，之后每个请求都等满 20 秒。记下来，由 watch_loop 停掉服务、交给启动器重启。
                logging.getLogger("cloakup.web").critical("工作台事件循环线程已停止（不是正常关闭），服务将退出并由启动器重启")
                try:
                    from .logbook import log
                    log('error', type='event_loop_stopped', actor='system', reason='loop_thread_exited', message='工作台事件循环线程已停止，服务将退出并由启动器自动重启；不需要人处理，反复出现请看 workbench-console 日志')
                except Exception:pass

    def loop_alive(self):
        return self.thread.is_alive() and not self.loop.is_closed()

    def call(self, coro, timeout=20):
        if not self.loop_alive():
            # 循环已停：立即失败（503），不让请求线程挂满 20 秒、越积越多。
            coro.close();raise LoopStopped("工作台事件循环已停止，服务正在重启")
        future=asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            # 调用方已经放弃：取消它的协程，免得超时的请求留在后台继续占用（11-28 状态快照积压）。
            future.cancel();raise

    def directory(self, job):
        return self.data / job["id"]

    @staticmethod
    def atomic_bytes(path: Path, value: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(value)
        tmp.replace(path)

    def persist(self, job):
        self._state_rev=getattr(self,'_state_rev',0)+1
        self.db.put("run", job["id"], job)
        self.atomic_bytes(self.directory(job) / "state.json", json.dumps(job, ensure_ascii=False).encode())
        # 阶段切换写进 state 日志：空档时能看出执行器停在哪一步、下次什么时候检查。
        seen = getattr(self, '_logged_stage', None)
        if seen is not None:
            current = (job.get('status'), job.get('autopilot_stage'), job.get('active_case_id'))
            if seen.get(job['id']) != current:
                from .logbook import log
                before = seen.get(job['id'])
                seen[job['id']] = current
                log('state', type='executor_stage', run_id=job['id'], status=job.get('status'),
                    stage=job.get('autopilot_stage'), before_stage=before[1] if before else None,
                    case_id=job.get('active_case_id'), next_check_at=job.get('next_check_at'),
                    account_runner=bool(job.get('account_runner')))

    def event(self, job, kind, message):
        # The browser/model may echo injected credentials in error messages.
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLOAKBROWSER_LICENSE_KEY"):
            value = os.environ.get(key)
            if value:
                message = str(message).replace(value, "[已隐藏]")
        job["events"].append({"at": time.time(), "kind": kind, "message": str(message)[:1200]})
        self.db.append(job["id"], {**job["events"][-1], "phase":job.get("phase")})
        from .logbook import log
        log('event', run_id=job['id'], kind=kind, message=str(message), status=job.get('status'), mode=job.get('mode'),
            stage=job.get('autopilot_stage'), case_id=job.get('active_case_id'), phase=job.get('phase'))
        job["events"] = job["events"][-250:]
        self.persist(job)

    def model_client(self):
        if self.client is None:
            self.client = ModelClient()
        return self.client

    def busy(self, platform: str | None = None):
        """活动运行。platform 为 None 返回任意活动运行（与改造前一致）；给平台时只返回该平台的活动运行，外加通用网页运行（平台 None，与所有平台都冲突）。"""
        active=(j for j in self.jobs.values() if j["status"] in ACTIVE)
        if platform is None:return next(active,None)
        return next((j for j in active if job_platform(j) in (platform,None)),None)

    @property
    def boss_session(self):
        return self.sessions.get('boss')

    @boss_session.setter
    def boss_session(self, session):
        if session is None:self.sessions.pop('boss',None)
        else:self.sessions['boss']=session

    def session_for(self, platform):
        """该平台保留的浏览器会话；测试替身没有 sessions 时兼容 boss_session。"""
        sessions=vars(self).get('sessions')
        if sessions is not None:return sessions.get(platform)
        return getattr(self,'boss_session',None) if platform=='boss' else None

    @property
    def active_session(self):
        """最近开始执行的运行的会话（多个平台同时执行时取最近的一个；运行状态显示用）。"""
        return next(reversed(self.active_sessions.values()),None) if self.active_sessions else None

    def runner_of(self, platform):
        """该平台活动中的账号执行器运行。"""
        return next((r for r in self.jobs.values() if r.get('account_runner') and r['status'] in ACTIVE and job_platform(r)==platform),None)

    async def diagnostics(self,jid):
        from urllib.parse import urlparse
        task=self.tasks.get(jid)
        chain=[]
        current=task.get_coro() if task else None
        for _ in range(24):
            if current is None:break
            code=getattr(current,'cr_code',None) or getattr(current,'gi_code',None)
            frame=getattr(current,'cr_frame',None) or getattr(current,'gi_frame',None)
            if code:chain.append({'function':code.co_name,'file':Path(code.co_filename).name,'line':frame.f_lineno if frame else None})
            current=getattr(current,'cr_await',None) or getattr(current,'gi_yieldfrom',None)
        session=self.boss_session
        resume_controls=None;menu_probe=None
        if session and self.browser_alive(session):
            from .boss_resume import inspect_permissions
            try:resume_controls=await asyncio.wait_for(inspect_permissions(session),3)
            except Exception:pass
        if session and self.browser_alive(session):
            from . import boss_chat
            try:menu_probe=await asyncio.wait_for(boss_chat.evaluate(session,MENU_PROBE_JS),3)
            except Exception:pass
        return {'menu_probe':menu_probe,'resume_controls':resume_controls,'run_id':jid,'status':self.jobs[jid]['status'],'phase':self.jobs[jid].get('phase'),
                'await_chain':chain,'browser_alive':self.browser_alive(session),
                'page_paths':[urlparse(p.url).path for p in session.context.pages] if session and session.context else []}

    def recipes(self):
        items = []
        for p in sorted((self.root / "recipes").glob("*.y*ml")):
            try:
                r = Recipe.load(p)
                items.append({"file": p.name, **r.to_dict()})
            except (OSError, ValueError, TypeError, KeyError, RecipeError):
                continue
        return items

    def recipe(self, filename):
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith((".yaml", ".yml")):
            raise ValueError("流程文件名不合法")
        return Recipe.load(self.root / "recipes" / filename)

    def execution_metrics(self,cases=None):
        """执行决策的累计数字。12-12：审计记录在自己的表里，按岗位记住已经数到第几条，每次只读新增的行（原来每次快照把全部审计扫一遍）。"""
        from . import case_audit
        cache=self.__dict__.setdefault('_metrics_cache',{});program=0;by_session={}
        def fold(slot,a):
            if a.get('kind')=='program_decision':slot['program']+=1
            t=(a.get('details') or {}).get('harness_trace')
            if t and t.get('session_id'):slot['traces'][t['session_id']]=t
        for c in (cases if cases is not None else self.cases.list()):
            slot=cache.setdefault(c['id'],{'seq':0,'program':0,'traces':{}})
            tail=self.db.audit_tail(c['id'])[0]
            if tail>slot['seq']:
                for a in self.db.audit_query(c['id'],after=slot['seq'],upto=tail):fold(slot,a)
                slot['seq']=tail
            extra={'program':0,'traces':{}}
            for a in case_audit._carried(c,self.db):fold(extra,a)  # 岗位上还带着、没入表的（没迁走的旧文档）
            program+=slot['program']+extra['program'];by_session.update(slot['traces']);by_session.update(extra['traces'])
        for r in self.jobs.values():
            for s in r.get('harness_steps',[]):
                t=s.get('harness_trace')
                if t and t.get('session_id'):by_session[t['session_id']]=t
        traces=list(by_session.values())
        return {'program_decisions':program,'model_decisions':len(traces),'gateway_requests':sum(t.get('gateway_requests',0) for t in traces),'runtime_reuses':sum(bool(t.get('runtime_reused')) for t in traces),'input_tokens':sum(t.get('input_tokens',0) for t in traces),'output_tokens':sum(t.get('output_tokens',0) for t in traces),'scope':'执行决策记录；不含规划与环境测试，历史未记录用量不计入'}

    def runtime_status(self):
        from .selection_recovery import public_records
        selection_recovery=public_records(self.jobs.values())
        blocked_selection=any(r['status']=='blocked' for r in selection_recovery)
        current=self.busy()
        recent=max((r for r in self.jobs.values() if r.get('mode') not in ('login','browser_open')),key=lambda r:r.get('created',0),default=None)
        session=self.active_session if self.browser_alive(self.active_session) else self.boss_session
        alive=self.browser_alive(session)
        stopped=not current and recent and recent.get('status') in ('failed','interrupted')
        label=('任务受阻 · 等待管理员' if blocked_selection and (not current or current.get('autopilot_stage') in ('standby','selection_blocked')) else '执行器待机 · 所有任务已暂停或结束' if current and current.get('account_runner') and not any(m['status']=='running' for m in self.account_execution.members()) and not current.get('manual_takeover') else '等待管理员处理' if current and current['status']=='waiting' else
               '任务已暂停' if current and current['status'] in ('paused','pausing') else
               '非执行时段 · 保留会话' if current and current.get('autopilot_stage')=='outside_window' else
               '休息中 · 保留会话' if current and current.get('autopilot_stage')=='resting' else
               '本小时页面操作已达上限 · 整点后继续' if current and current.get('autopilot_stage')=='action_budget_hour' else
               '本小时整页跳转已达上限 · 整点后继续' if current and current.get('autopilot_stage')=='action_budget_navigate' else
               '低速期 · 稍等再继续' if current and current.get('autopilot_stage')=='action_budget_burst' else
               '今天页面操作已达上限 · 下一个执行时段继续' if current and current.get('autopilot_stage')=='action_budget_day' else
               '发布版本已变化 · 需暂停并恢复任务' if current and current.get('autopilot_stage')=='release_changed' else
               '等待规划或策略更新' if current and current.get('autopilot_stage')=='waiting_policy' else
               '页面读取待重试' if current and current.get('autopilot_stage')=='read_retry' else
               '会话选择自动恢复中' if current and current.get('autopilot_stage')=='selection_retry' else
               '等待下一轮检查' if current and current.get('autopilot_stage')=='waiting_next_cycle' else
               '任务执行中' if current else '任务异常停止' if stopped else '暂无运行任务')
        last=current.get('events',[])[-1]['at'] if current and current.get('events') else None
        return {'checked_at':time.time(),'application':'online','database':'readable',
                'service_instance_id':self.service_instance_id,'browser_instance_id':getattr(session,'instance_id',None) if alive else None,
                'executor_heartbeat_at':current.get('executor_heartbeat_at') if current else None,
                'monitor_heartbeat':self.monitor_heartbeat,'task_state':label,
                'task_id':current['id'] if current else recent['id'] if recent else None,
                'task_status':current['status'] if current else recent.get('status') if recent else None,
                'task_error':recent.get('error') if stopped else current.get('error') if current else None,
                'browser_alive':alive,'browser_url':__import__('cloakup.browser_view',fromlist=['x']).browser_url(adapter_for('boss')),'browser_hint':__import__('cloakup.browser_view',fromlist=['x']).desk_hint(adapter_for('boss')),
                'last_event_at':last,'next_check_at':current.get('next_check_at') if current else None,
                'selection_recovery':selection_recovery,
                'needs_attention':bool(blocked_selection or stopped or current and (current['status']=='waiting' or current.get('autopilot_stage')=='release_changed')),
                'slow_progress':bool(current and current['status']=='running' and label not in ('等待下一轮检查','非执行时段 · 保留会话','休息中 · 保留会话','等待规划或策略更新','页面读取待重试','会话选择自动恢复中','任务受阻 · 等待管理员') and last and time.time()-last>180)}

    async def refresh_capacity(self):
        from .capacity import license_capacity
        try:self.license_capacity=await asyncio.to_thread(license_capacity)
        except Exception:self.license_capacity={'state':'unreachable','limit':None,'active':None,'checked_at':time.time()}
        return self.capacity_status()

    def capacity_status(self):
        # 11-29 猎聘第 2 批：每个平台各自保留一个会话、各自执行；账号执行器是否在干活看它自己平台的运行中岗位。
        active={id(s) for s in self.active_sessions.values()}
        sessions={id(s):s for s in (*self.active_sessions.values(),*self.sessions.values()) if self.browser_alive(s)}
        executing=sum(1 for k,s in sessions.items() if k in active and s.job.get('status') in ('running','waiting') and not s.job.get('manual_takeover') and not (s.job.get('account_runner') and not self.account_execution.case_ids(adapter_of(s).environment_id)))
        return {'license':copy.deepcopy(self.license_capacity),'local_running':executing,'local_retained':len(sessions)-executing,
                'local_instances':len(sessions),'queued':sum(j['status']=='queued' for j in self.jobs.values()),
                'can_release_boss':self.browser_alive(self.boss_session) and not any(j.get('release_requested') and j['status'] in ACTIVE for j in self.jobs.values()) and not self.account_execution.case_ids(BOSS_ENV) and not (self.busy('boss') or {}).get('manual_takeover'),
                'policy':'paused_account_yields_to_queue'}

    async def release_browser_seat(self):
        lock=getattr(self,'_browser_diagnostic_lock',None)
        if lock and lock.locked():raise ValueError('执行器核验正在使用浏览器，请等待完成后释放席位')
        if self.account_execution.case_ids(BOSS_ENV):raise ValueError('请先暂停该账号的所有任务，再释放浏览器席位')
        if any(m['status']=='sending' for c in self.cases.list() for p in c['candidates'].values() for m in p.get('outbox',[])):
            raise ValueError('仍有消息发送中，请等待回执核验后释放')
        return await self.close_platform_browser('boss')

    async def close_platform_browser(self,platform):
        """12-12 账号交接：按平台关浏览器（BOSS 释放席位也走这里）。本平台执行器还在：请它让出（取消运行，收尾时关浏览器）并返回 releasing；否则关掉保留的会话。"""
        owner=self.runner_of(platform)
        if owner:
            if owner.get('manual_takeover'):raise ValueError('管理员接管中，请先交还自动化')
            owner.update(release_requested=True,status='cancelling')
            self.event(owner,'operator','请求释放浏览器席位，保留资料及任务暂停状态')
            self.tasks[owner['id']].cancel()
            return {'status':'releasing'}
        session=self.session_for(platform)
        if self.browser_alive(session):
            if any(s is session for s in self.active_sessions.values()):raise ValueError('浏览器正在执行其他操作，请先暂停或停止')
            await session.close()
            if self.sessions.get(platform) is session:self.sessions.pop(platform,None)
        for job in self.jobs.values():
            if job.get('browser_kept_open') and job_platform(job) in (platform,None):job['browser_kept_open']=False;self.persist(job)  # 浏览器已释放：待办不再承诺自动检查
        return {'status':'released'}

    def handover_blocker(self,platform):
        """12-12 账号交接进行中（preparing/archived）或回滚中：该平台不开始任何运行或任务，返回说明；waiting_login 时登录、打开浏览器照常。"""
        from . import account_handover as ah
        return ah.blocker(vars(self).get('db'),platform,vars(self).get('account_handover_rollbacks') or ())

    def case_write_blocker(self,case_id):
        """12-12 账号交接写库或回滚期间，管理员对该平台岗位的整份写入（岗位配置、必须项、自动沟通、简历归档请求、决策重试等）先不做，返回说明。"""
        from . import account_handover as ah
        try:platform=self.db.get('case',case_id).get('platform') or 'boss'
        except (FileNotFoundError,KeyError,ValueError):return None
        return ah.blocker(self.db,platform,self.account_handover_rollbacks,head='岗位没有改动',tail='不修改该平台的岗位记录')

    def account_handover_preview(self,env_id):
        from . import account_handover as ah
        return ah.preview(self,env_id)

    async def start_account_handover(self,env_id,body):
        """12-12 账号交接：建记录（preparing）后立即返回，暂停、等安全点、关浏览器、存档、清理在后台做（account_handover.run）。"""
        from . import account_handover as ah
        rec=ah.begin(self,env_id,body)
        self.account_handover_flows[rec['platform']]=asyncio.create_task(ah.run(self,rec['id']))
        return rec

    async def rollback_account_handover(self,env_id,body=None):
        from . import account_handover as ah
        return await ah.rollback(self,env_id,accept_lost_changes=isinstance(body,dict) and body.get('accept_lost_changes') is True)

    def resume_account_handovers(self):
        from . import account_handover as ah
        return ah.resume_open(self)

    def note_platform_login_ok(self,platform):
        from . import account_handover as ah
        return ah.note_login_ok(self.db,platform)

    async def snapshot(self,fresh=False):
        """状态快照放到工作线程里算；同一时间只算一份，并发的请求共用这一份结果（只读）。
        11-28：快照涨到 27 MB、每次约 2.2 秒，原先直接在事件循环上算，堵住了操作浏览器的事件循环（首聊点击超时）。
        11-28 16:10：改成锁内排队后，调用方超时离开、排队的计算仍逐个执行；页面每 2.5 秒拉一次，积压只增不减，状态全部超时。"""
        return (await self.snapshot_entry(fresh))['state']

    def _state_mark(self):
        """12-11：便宜地看状态有没有变：库里最近一次写入（storage.change_mark）加内存里各运行记录的阶段；不读任何正文。"""
        runs=tuple((j.get('id'),j.get('status'),j.get('autopilot_stage'),j.get('active_case_id'),j.get('next_check_at'),bool(j.get('pause_requested')),
                    (j.get('interaction') or {}).get('id'),len(j.get('events') or ())) for j in list(self.jobs.values()))
        busy=self.busy()
        return (self.db.change_mark(),getattr(self,'_state_rev',0),hash(runs),busy['id'] if busy else None)

    async def snapshot_entry(self,fresh=False):
        """一份状态快照连同它的标识：{'state','etag','at','mark'}（HTTP 层另存序列化后的 'body'）。
        12-11：没变化就沿用上一份，两次重算至少隔 SNAPSHOT_MIN_GAP 秒，最旧 SNAPSHOT_MAX_AGE 秒；fresh（管理员刚点了操作）立刻重算。"""
        loop=asyncio.get_running_loop();entry=getattr(self,'_snapshot_entry',None)
        if SNAPSHOT_REUSE and entry and not fresh:
            age=time.time()-entry['at']
            if age<SNAPSHOT_MIN_GAP:return entry
            if age<SNAPSHOT_MAX_AGE and await loop.run_in_executor(None,self._state_mark)==entry['mark']:return entry
        task=getattr(self,'_snapshot_task',None)
        if fresh and task is not None and not task.done():
            # 正在算的那份是在这次操作之前开始的：等它算完，再算一份新的。
            try:await asyncio.shield(task)
            except Exception:pass
            task=getattr(self,'_snapshot_task',None)
        if task is None or task.done():
            task=self._snapshot_task=asyncio.ensure_future(self._compute_snapshot())
        # shield：某个调用方超时被取消，不影响正在算、其他调用方还在等的这一份。
        # 不在事件循环上再深拷贝 27 MB：快照本身已是与运行状态隔离的副本，并发调用方只读（序列化后返回）。
        return await asyncio.shield(task)

    async def _compute_snapshot(self):
        loop=asyncio.get_running_loop()
        for attempt in range(3):
            try:
                # 标记在算之前取：算的过程中又有变化，下一次请求会看出不同、再算一份。
                mark=await loop.run_in_executor(None,self._state_mark)
                state=await loop.run_in_executor(SNAPSHOT_POOL,self._snapshot_now)
                entry=self._snapshot_entry={'state':state,'etag':uuid.uuid4().hex,'at':time.time(),'mark':mark}
                return entry
            except RuntimeError:
                # 执行器正好在改任务记录（字典在拷贝途中变了大小）：重算一次；三次都撞上才报错。
                if attempt==2:raise

    def _snapshot_now(self):
        from .prompts import prompt_defaults
        from .action_gateway import ActionLedger
        from .screening import stats as screening_stats
        from importlib.metadata import version,PackageNotFoundError
        steps={};began=time.perf_counter()
        def T(name,fn,*args):
            # 12-10：分步计时，只在整份快照慢的时候记日志（见 _note_snapshot_timing）。
            t=time.perf_counter()
            try:return fn(*args)
            finally:steps[name]=round(steps.get(name,0.0)+time.perf_counter()-t,3)
        week=time.time()-7*86400  # 任务页“近 7 天初筛”统计行
        try:harness_version=version('deepseek-harness-sdk')
        except PackageNotFoundError:harness_version=None
        # 11-30 工作台刷新慢：岗位从库里只读一遍（线上一遍约 0.7 秒，原来读两遍）；待办推导用一份深拷贝，输出用原样。
        raw=T('cases_list',self.cases.list);locks=locked_tasks(self.db,[c['id'] for c in raw])
        cases=[{**c,"editable_config":view_config(c),"config_locked_by":locks.get(c['id'])} for c in T('cases_copy',copy.deepcopy,raw)]
        todos=T('attention',self.attention.reconcile,list(self.jobs.values()),cases)
        executor_signature=environment_signature();browser_instance=getattr(self.boss_session,'instance_id',None) if self.browser_alive(self.boss_session) else None
        executor_checks=[{**r,'current':bool(browser_instance and r.get('browser_instance_id')==browser_instance and r.get('signature')==executor_signature)} for r in self.db.list('executor_check')[:20]]
        ready = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        state=T('final_copy',copy.deepcopy,{"greeting_readiness":self.db.list("greeting_readiness"),"scenario_workspace":T('scenario_workspace',self.scenario_workspace.catalog),"agent_workspace":T('agent_workspace',self.agent_workspace.catalog),"notifications":__import__("cloakup.task_notifications",fromlist=["status"]).status(self),"prompt_defaults":prompt_defaults(),"planning_runtime":{"name":"DeepSeek Harness","version":harness_version,"enabled":bool(harness_version),"profile":"sdk-minimal","scope":"全场景任务规划与持续决策","tools":"disabled"},"planning_dialogues":self.db.list("planning_dialogue"),"planning_requests":self.db.list("planning_request"),"execution_metrics":T('execution_metrics',self.execution_metrics,cases),"followup_policy":self.followup_policy(),"actions":T('actions',ActionLedger(self.db).list),"task_plans":T('task_plans',self.task_plan_records,raw),"answer_policy":{"version":ANSWER_POLICY_VERSION,"order":ANSWER_ORDER},"browser_capacity":self.capacity_status(),"account_execution":self.account_execution.view(self.runner_of('boss'),self.browser_alive(self.boss_session)),"platforms":platform_state(self.db),"liepin_search_options":__import__("cloakup.browser_errands",fromlist=["search_options_view"]).search_options_view(self.db),"account_handovers":__import__("cloakup.account_handover",fromlist=["states"]).states(self.db),"account_environments":[{**self.account_execution.view(self.runner_of(a.platform),self.browser_alive(self.session_for(a.platform)),env=a.environment_id),"budget":self.account_execution.action_budget(env=a.environment_id)} for a in registered()],"runtime_status":self.runtime_status(),"attention":todos,"sourcing_overview":T('sourcing_overview',sourcing_overview,cases,list(self.jobs.values()),self.db),"job_overview":T('job_overview',self.job_overview,cases),"today":T('today',self.today_view,cases),"token": self.token, "model": default_model(), "model_ready": ready,
            "ui_version": str((ASSETS / "app.js").stat().st_mtime_ns),
            "definitions": self.definitions.list(), "readiness": self.latest_readiness(), "executor_checks": executor_checks, "database": self.db.backend, "runtime": "docker" if Path("/.dockerenv").exists() else "local",
            "capabilities": {"boss_first_contact": True, "boss_recommend": True, "boss_autopilot": True},
            "cases": [{**c,**state_audit(c,self.db),"editable_config":view_config(c),"anonymous_draft":draft_anonymous_job(c),"config_locked_by":locks.get(c['id']),"jd_review":jd_review(c),"screening_stats":screening_stats(c,week),**({"search_recent":__import__('cloakup.liepin_search_plan',fromlist=['x']).recent_searches(c,db=self.db)} if c.get('platform')=='liepin' else {})} for c in raw], "recipes": self.recipes(), "runs": [{"created":0,"params":{},"mode":"login","task":"历史浏览器恢复记录",**j,**state_run_events(j),"can_recover_login":can_recover_login(j)} for j in sorted(self.jobs.values(), key=lambda j: j.get("created",0), reverse=True)],
            "busy": self.busy()["id"] if self.busy() else None})
        self._note_snapshot_timing(steps,time.perf_counter()-began)
        return state

    def _note_snapshot_timing(self,steps,seconds):
        """12-10 现场：工作台状态一次 16–18 秒，不知道花在哪一步。慢（≥ SNAPSHOT_SLOW_SECONDS）才记，两条之间至少隔 SNAPSHOT_TIMING_GAP 秒；
        只记步骤名和秒数，other 是没单独计时的部分（含逐岗位拼输出）。"""
        if seconds<SNAPSHOT_SLOW_SECONDS or time.time()-getattr(self,'_snapshot_timing_at',0)<SNAPSHOT_TIMING_GAP:return
        self._snapshot_timing_at=time.time()
        from .logbook import log
        log('state',type='snapshot_timing',actor='system',seconds=round(seconds,3),steps={**steps,'other':round(max(0.0,seconds-sum(steps.values())),3)})

    def today_view(self,cases):
        """首页“今天”的只读视图；cases 须是完整、未过滤的岗位列表（账号已用额度由它算）。算不出来只给兜底文字，不拖垮整个状态。"""
        from . import today
        try:return today.build(self.db,self.cases,cases,self.account_execution.members(),self.account_execution.round_availability)
        except Exception:
            logging.getLogger('cloakup.web').exception('today view failed')
            return {'error':'今天的数据暂时算不出来'}

    def job_overview(self,cases):
        """寻访任务岗位区的只读视图；单个任务算不出来只给该任务带上原因，不影响整个状态。"""
        from . import job_changes
        from .scenarios import is_sourcing
        views={};context=None
        for task in self.definitions.list():
            if not is_sourcing(task['config'].get('engine')):continue
            try:
                context=context or job_changes.overview_context(self.db,cases)
                views[task['id']]=job_changes.overview(self.db,task,cases,context)
            except Exception as exc:views[task['id']]={'jobs':[],'changes':[],'error':'岗位视图暂时无法读取：'+(str(exc)[:200] or type(exc).__name__)}
        return views

    @staticmethod
    def browser_alive(session):
        try:
            return bool(session and session.context is not None and (not session.page.is_closed() or any(not p.is_closed() for p in getattr(session.context,'pages',[]))))
        except (AttributeError, RuntimeError):
            return False

    def latest_readiness(self):
        reports = self.db.list('readiness')
        if not reports: return None
        report = reports[0]
        report['fresh'] = report['status']=='passed' and time.time()-report.get('finished_at',0)<600 and report.get('signature')==environment_signature()
        report['executor_current']=report['status']=='passed' and report.get('executor',{}).get('status')=='passed' and report.get('executor',{}).get('contract')=='executor-v1' and report.get('signature')==environment_signature()
        report.pop('signature',None)
        return report

    async def test_environment(self, body=None):
        if self.preflight_task and not self.preflight_task.done():
            return {'id':self.db.list('readiness')[0]['id']}
        # 11-29 猎聘第 2 批终审 Important 2：环境检查只查 BOSS，只看 BOSS 的运行与 BOSS 环境的成员；猎聘任务在跑不挡 BOSS 的自动重启、重启后恢复与手动检查。
        owner=busy_on(self,'boss')
        if owner and (not owner.get('account_runner') or owner.get('manual_takeover') or owner.get('active_case_id') or any(m['status']=='running' and m.get('environment_id',BOSS_ENV)==BOSS_ENV for m in self.account_execution.members())):
            raise ValueError('请先暂停全部账号任务并等待安全点，再测试环境')
        report={'id':uuid.uuid4().hex,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[]}
        reuse={}
        if (body or {}).get('retry_failed') is True:
            from .platform import reusable_preflight
            previous=next(iter(self.db.list('readiness')),None)
            reuse=reusable_preflight(previous,report['signature'],report['started_at'])
            if 'executor' in reuse:
                report['executor']=copy.deepcopy(previous['executor'])
        self.db.put('readiness',report['id'],report)
        self.preflight_task=asyncio.create_task(preflight(self,report,reuse=reuse))
        return {'id':report['id']}

    def phase(self, job, phase, message):
        job['phase']=phase
        job.setdefault('phases',[]).append({'phase':phase,'at':time.time(),'message':message})
        self.event(job,'phase',message)

    def record_plan(self,job,plan,origin):
        job['plan']=copy.deepcopy(plan)
        self.db.put('plan',job['id'],{'id':job['id'],'task_id':job['task_id'],'task_revision':job['task_snapshot']['revision'],'origin':origin,'plan':plan,'at':time.time()},history=True)
        self.event(job,'plan','探索计划已持久化')

    async def save_definition(self,body,key=None):
        if key and any(m['id']==key and m['status']=='running' for m in self.account_execution.members()):raise ValueError('请先暂停该账号任务再修改配置')
        if key and self.busy() and self.busy().get('task_id')==key: raise ValueError('任务正在执行，请先停止后再修改配置')
        from .scenarios import is_sourcing
        if is_sourcing(body.get('config',{}).get('engine')):
            for cid in body['config'].get('case_ids',[]): self.cases.load(cid)
        result=self.definitions.save(body,key)
        from .agent_workspace import release_exempt
        if is_sourcing(result['config']['engine']) and not release_exempt(result['config']):self.agent_workspace.bootstrap(result['id'])
        return result

    def task_plan_records(self,loaded=None):
        """loaded：调用方已经读好的岗位列表（12-12：状态快照传进来，不再从库里重读一遍，线上约 1 秒）；只读使用。"""
        from .task_planning import accepted_signatures
        records=[];known={c['id']:c for c in loaded or ()}
        # 同一次调用内按任务复用当前签名：一个任务可有数十条历史计划，
        # 逐条重新加载大体积岗位文档会长时间占用事件循环，阻塞浏览器操作。
        signatures={}
        for p in self.db.list('plan'):
            item=copy.deepcopy(p)
            try:
                key=p['task_id']
                if key not in signatures:
                    definition=self.planning.definition(key)
                    cases=[known[cid] if cid in known else self.cases.load(cid) for cid in definition['config'].get('case_ids',[])]
                    signatures[key]=accepted_signatures(definition,cases)
                item['stale']=p.get('signature') not in signatures[key]
            except (KeyError,FileNotFoundError):item['stale']=True
            records.append(item)
        return records

    async def generate_definition_plan(self,key,conversation=False):
        releases=[r for r in self.db.list('agent_release') if r['id']==key]
        if releases:
            records=[p for p in self.task_plan_records() if p.get('task_id')==key and not p.get('stale')]
            if records:return records[0]
            raise ValueError('该任务的计划须在规划端 Agent 草案中生成、验证后发布')
        from .task_planning import generate_boss_plan,planning_signature
        from .harness_runtime import get_harness
        if not conversation and any(r['task_id']==key and r['status'] in ('queued','running','failed') for r in self.db.list('planning_request')):raise ValueError('请先完成规划对话中的请求，失败时重试原请求')
        definition=self.planning.definition(key)
        cases=[self.cases.load(cid) for cid in definition['config'].get('case_ids',[])]
        prior=next((p for p in self.db.list('plan') if p.get('task_id')==key and p.get('origin')=='llm'),None)
        if prior:definition['previous_plan']=prior['plan']
        record=await asyncio.wait_for(generate_boss_plan(get_harness(LLM(self.model_client()),self.root,"task-planning"),definition,cases,conversation=conversation),timeout=150)
        latest=self.planning.definition(key)
        if record['signature']!=planning_signature(latest,[self.cases.load(cid) for cid in latest['config'].get('case_ids',[])]):
            raise ValueError('生成期间配置变化，本次计划未采用，请重新生成')
        held=Workbench.handover_blocker(self,task_platform(self.db,key))  # 12-12：生成期间开始了账号交接，下面会整份写岗位
        if held:raise ValueError('本次计划未采用：'+held.split('：',1)[1]+'；请交接写完后重新生成')
        self.db.put('plan',record['id'],record,history=True)
        for cid in latest['config'].get('case_ids',[]):
            case=self.cases.load(cid);changed=False
            for person in case['candidates'].values():
                if person.get('decision_hold') or person.get('decision_wait_until'):
                    if person.get('decision_hold'):person['decision_hold']['retry_at']=0
                    person['decision_wait_until']=0;person['harness_wait_count']=0
                    person.pop('harness_decision',None);changed=True
            if changed:self.cases.audit(case,'harness_plan_updated',plan_id=record['id'],reason='新计划已生成，下轮重新观察；不启动暂停任务或重发未知消息')
        return record

    def verify_account_plan(self,task_id,case_id,run_id):
        for p in self.task_plan_records():
            if p['task_id']!=task_id or p.get('stale'):continue
            if case_id in p.get('observed_case_ids',[]):return
            p.pop('stale',None)
            p.setdefault('observed_case_ids',[]).append(case_id)
            p.update(verification='menu_observed',verification_run_id=run_id,verified_at=time.time())
            self.db.put('plan',p['id'],p,history=True);return

    def inherit_selection_recovery(self, owner, case_ids):
        records={}
        for prior in self.jobs.values():
            for cid,record in prior.get('selection_recovery',{}).items():
                if cid in case_ids and record.get('updated_at',0)>=records.get(cid,{}).get('updated_at',-1):records[cid]=copy.deepcopy(record)
        owner.setdefault('selection_recovery',{}).update(records)

    def risk_cooldown(self, now=None, platform='boss'):
        """11-28 警告后降强度：账号还在硬风控冷静期内时返回结束时刻（D+4 日 0 点），否则 None。冷静期按平台各自算。"""
        return cooldown_end(self.account_execution.db,now,platform=platform)

    def resume_blocker(self, task_id):
        """启动／恢复该任务会被哪条前置检查拒绝（发布验收、环境核验、简历目标、岗位绑定、岗位冲突）；能启动时返回 None。
        系统自动恢复前先查：这些问题刷新页面修不好，就不去碰页面。"""
        cooling=task_cooldown(self,task_id)
        if cooling:return platform_cooldown_text(cooling,member_platform(self,task_id))
        if risk_unacknowledged(next((m for m in self.account_execution.members() if m['id']==task_id),None)):return RISK_UNACKNOWLEDGED
        if member_platform(self,task_id)=='boss' and account_incident.waiting_for_admin(self.account_execution.db):return RISK_UNACKNOWLEDGED
        try:Workbench._check_startable(self,task_id)
        except Exception as exc:
            # 只换了执行代码（release_changed）：发起自动验收发布；页面自愈下次检查时前置条件通过，再由它恢复任务。
            if isinstance(exc,StartBlocked) and exc.code=='release_changed' and hasattr(self,'request_auto_release'):self.request_auto_release(task_id,'page_heal')
            return str(exc) or type(exc).__name__  # 任何意外都当作“不能自动恢复”，交给管理员
        return None

    def _check_startable(self, task_id):
        definition=self.definitions.get(task_id);cfg=definition['config']
        from .agent_workspace import assert_release_ready
        assert_release_ready(self,task_id)
        # 11-29 猎聘第 2 批 Task 9：已注册页面适配的寻访场景（BOSS、猎聘）都可启动；没注册的平台仍按原文拒绝。
        from .scenarios import is_sourcing, scenario_for_engine
        if not is_sourcing(cfg['engine']):raise ValueError('该任务不是账号寻访任务')
        platform=scenario_for_engine(cfg['engine'])['platform']
        if not has_adapter(platform):raise ValueError(UNREGISTERED_SCENARIO)
        boss=platform=='boss'
        try:self.db.get('agent_release',task_id);governed=True
        except FileNotFoundError:governed=False
        # 环境快速测试（executor_current）会打开 BOSS 页面，只核验 BOSS 执行器；猎聘任务照样要通过草案 → 验收 → 发布（上面的 assert_release_ready），
        # 不要求这项测试。猎聘的页面级验收场景与环境检查放到第 3 批，在第一次写入之前补上（本批裁定，管理员可推翻）。
        if boss and governed and not (self.latest_readiness() or {}).get('executor_current'):
            raise ValueError('当前环境与执行器尚未通过核验，请先在执行环境 → 环境检查运行快速测试；模型验收不能代替浏览器执行核验')
        ids=cfg['case_ids'];selected=[self.cases.load(cid) for cid in ids]
        received=sum(bool(p.get('resumes')) for c in selected for p in c['candidates'].values() if not p.get('alias_of'))
        if cfg.get('sourcing_mode','continuous')=='quota' and received>=cfg.get('target_resumes',1):raise ValueError(f"任务已达到简历目标（已收到 {received} 位，目标 {cfg.get('target_resumes',1)} 位），请先调整目标人数后再启动")
        if boss and any(not c.get('autonomy',{}).get('enabled') or not c['job'].get('snapshot') for c in selected):
            raise ValueError('请先绑定岗位并启用自动化')
        if not boss:
            # 猎聘岗位不读 JD（没有 job.snapshot），绑定的是平台上正在发布的职位（platform_job，浏览器代办写入）；岗位必须明确记为本平台。
            label=platform_label(platform)
            other=[c['job'].get('label') or c['id'] for c in selected if c.get('platform')!=platform]
            if other:raise ValueError('岗位「'+'」「'.join(other)+f'」不是{label}岗位，不能由{label}任务运行')
            if any(not c.get('autonomy',{}).get('enabled') or (c.get('platform_job') or {}).get('platform')!=platform for c in selected):
                raise ValueError(f'请先绑定{label}职位并启用自动化')
        env=adapter_for(platform).environment_id
        old=[m for m in self.account_execution.members() if m['id']!=task_id and m['status']!='stopped']
        if any(set(m['case_ids']) & set(ids) for m in old):raise ValueError('岗位已由另一个账号任务管理，请在原任务继续，避免重复调度')
        all_ids=list(dict.fromkeys([cid for m in old for cid in m['case_ids']]+ids))
        # 同名岗位只在同一平台的执行器里分不清；BOSS 与猎聘各自分流，不同平台同名不拦（只有 BOSS 成员时与原来相同）。
        same=list(dict.fromkeys([cid for m in old if m.get('environment_id',BOSS_ENV)==env for cid in m['case_ids']]+ids))
        names=[self.cases.load(cid)['job']['label'] for cid in same]
        if len(names)!=len(set(names)):raise ValueError('同名岗位不能可靠分流，请先区分名称')
        return ids,all_ids

    async def start_account_task(self, task_id, *, actor='admin', reason='start_or_resume'):
        if self.preflight_task and not self.preflight_task.done():raise ValueError('环境与执行器核验进行中，请等待完成后启动任务')
        handover=Workbench.handover_blocker(self,task_platform(self.db,task_id))
        if handover:raise StartBlocked('任务没有启动：'+handover.split('：',1)[1],'account_handover_in_progress')
        # 11-28 二批终审：平台风险提示之后管理员还没恢复过的任务，系统的任何恢复入口都不启动（自动发布、页面恢复、启动交接、看护、重启恢复）。
        if actor!='admin' and risk_unacknowledged(next((m for m in self.account_execution.members() if m['id']==task_id),None),vars(self).get('auto_release_admin',{}).get(task_id)):
            raise StartBlocked(RISK_UNACKNOWLEDGED,'platform_risk_notice')
        # 12-24 issue #86：账号异常以账号记录为准：管理员还没点过“继续”，BOSS 上的任何任务都不由系统启动（任务记录上没有这次提示的也一样）。
        boss=member_platform(self,task_id)=='boss';incident=account_incident.current(self.account_execution.db) if boss else {}
        admin=actor=='admin' or (vars(self).get('auto_release_admin',{}).get(task_id) or 0)>(incident.get('last_seen_at') or 0)
        if not admin and boss and account_incident.waiting_for_admin(self.account_execution.db):raise StartBlocked(RISK_UNACKNOWLEDGED,'platform_risk_notice')
        # 11-29 审阅修复 A1a：只能管理员恢复的页面问题暂停（猎聘看不懂的弹窗），系统的任何恢复入口都不启动。
        from .selection_recovery import admin_only_pause
        if actor!='admin' and admin_only_pause(next((m for m in self.account_execution.members() if m['id']==task_id),None) or {}):
            raise StartBlocked(ADMIN_ONLY_PAUSE,'admin_only_pause')
        # 11-28 警告后降强度：硬风控冷静期（3 个自然日）内，管理员的启动／恢复同样拒绝；期满后按原规则只能管理员恢复。冷静期按任务所在平台看。
        cooling=task_cooldown(self,task_id)
        if cooling:
            from .logbook import log
            log('state',type='platform_risk_cooldown',step='start_refused',task_id=task_id,actor=actor,reason='platform_risk_cooldown',until=cooling)
            raise StartBlocked('任务没有启动：'+platform_cooldown_text(cooling,member_platform(self,task_id)),'platform_risk_cooldown')
        ids,all_ids=Workbench._check_startable(self,task_id)
        # 12-02 猎聘第 3b 批 Task 7（设计 6.3）：管理员恢复“风险提示之后还没恢复过”的任务时，这个平台的首聊级别退回第 1 级（只管本平台；BOSS 没有级别，不做）。
        # 放在启动检查通过之后、真正启动之前：之后启动没成功也只是更严，再次恢复时已在第 1 级，不重复记。
        lowered=Workbench.reset_outreach_level_after_risk(self,task_id) if actor=='admin' else None
        if boss and admin:
            # 更新前留下的、还没确认过的风险提示：同样从这次恢复开始低速，不算次数。
            member=next((m for m in self.account_execution.members() if m['id']==task_id),None)
            if risk_unacknowledged(member) and not incident.get('open') and member['platform_risk']['at']>(incident.get('closed_at') or 0):account_incident.note(self.account_execution.db,'platform_risk',counted=False)
        # 异常还没结束或在低速期里：这次启动后的第一轮只读。
        if boss and account_incident.limited(self.account_execution.db) and reason not in READONLY_RESUME_REASONS:readonly='incident_resumed'
        else:readonly=reason if reason in READONLY_RESUME_REASONS else None
        from .agent_workspace import task_release_exempt
        if task_release_exempt(self.db,task_id):
            # 修正轮 1（R1）：只读接入平台的任务不过发布门槛；每次启动记一条。12-01 第 3a 批猎聘打开写入后不再豁免（release_exempt 自动失效）。
            from .logbook import log
            log('state',type='release_gate_exempt',task_id=task_id,platform=task_platform(self.db,task_id),actor=actor,reason='readonly_platform')
        # 11-29 猎聘第 2 批 Task 3：每个平台一个执行器。只并入本任务平台的执行器（不会把猎聘成员塞进 BOSS 执行器，反之亦然），执行器只管本平台成员的岗位。
        platform=task_platform(self.db,task_id);env=adapter_for(platform).environment_id;ekw={} if platform=='boss' else {'env':env}
        all_ids=list(dict.fromkeys([cid for m in platform_members(self.account_execution,env) if m['id']!=task_id and m['status']!='stopped' for cid in m['case_ids']]+ids))
        current=busy_on(self,platform)
        if current and not current.get('account_runner'):raise ValueError('执行环境正被其他操作占用，请待当前操作完成')
        if current:
            self.inherit_selection_recovery(current,all_ids)
            current['params']['new_contacts']=True
            if readonly:
                current['restart_readonly']=list(dict.fromkeys([*(current.get('restart_readonly') or []),*ids]))
                current['restart_readonly_reasons']={**(current.get('restart_readonly_reasons') or {}),**{cid:readonly for cid in ids}}
                current['restart_readonly_tried']=[cid for cid in current.get('restart_readonly_tried') or [] if cid not in ids]  # 12-10：新一次只读核对，重新算“试过没有”
            self.persist(current)
            if boss and admin:account_incident.resumed(self.account_execution.db)  # 真正启动了才算管理员恢复过
            self.account_execution.set_task(task_id,ids,'running',actor=actor,reason=reason,**ekw)
            if lowered:Workbench.level_reset_event(self,current,platform)
            return {'id':current['id'],'environment_id':env}
        # A single owner per platform runs all of that platform's memberships, never one loop per task.
        result=await self.create({'mode':ACCOUNT_RUNNER_MODES[platform],'params':{'case_ids':all_ids,'continuous':True,'new_contacts':True}},internal=True)
        if boss and admin:account_incident.resumed(self.account_execution.db)
        self.account_execution.set_task(task_id,ids,'running',actor=actor,reason=reason,**ekw)
        owner=self.jobs[result['id']];owner['account_runner']=True;owner['task']=runner_task(platform,'招聘账号执行器 · 统一收件与岗位调度')
        # 执行器出错后由看护自动重启、代码更新后自动发布再恢复、页面问题处理好后系统恢复（page_recovered）：
        # 这些岗位在本次运行的第一轮只读核对（autopilot.recovery_pass），不回复、不首聊，核对完才恢复正常。
        if readonly:owner.update(restart_readonly=list(ids),restart_readonly_reasons={cid:readonly for cid in ids})
        # Retain recovery budgets across service/run restarts. Starting a task
        # does not prove the previously blocked page is safe or working again.
        self.inherit_selection_recovery(owner,all_ids)
        self.persist(owner)
        if lowered:Workbench.level_reset_event(self,owner,platform)
        return {**result,'environment_id':env}

    def reset_outreach_level_after_risk(self,task_id):
        """管理员恢复的这个任务带着还没确认过的平台风险提示（暂停着，或当时没在运行只记下）：有级别表的平台把首聊级别退回第 1 级，锁定不动。
        返回退回之前的级别（级别真的变了时），否则 None（已在第 1 级时不再写库）。"""
        from . import outreach_level
        platform=member_platform(self,task_id)
        if platform not in outreach_level.LEVELS:return None
        member=next((m for m in self.account_execution.members() if m['id']==task_id),None)
        if not risk_unacknowledged(member):return None
        return Workbench.reset_outreach_level_for_risk(self,platform,None)

    def reset_outreach_level_for_risk(self,platform,job):
        """平台风险提示把有级别表的平台的首聊级别退回第 1 级（outreach_level.reset，锁定不动）；没有级别表的平台（BOSS）什么都不做。
        12-02 终审：级别真的变了时，在给出的运行上写一条事件（日报归“首聊额度调整”，不需要处理），返回退回之前的级别；否则返回 None。"""
        from . import outreach_level
        if platform not in outreach_level.LEVELS:return None
        before=outreach_level.current(self.account_execution.db,platform)
        try:outreach_level.reset(self.account_execution.db,platform,'platform_risk')
        except ValueError:  # 与管理员的调整同时写、重算后仍写不进去：只记日志，不挡住风险提示的停止流程；之后管理员恢复时再退一次
            from .logbook import log
            log('error',type='outreach_level_bookkeeping',platform=platform,reason='reset_conflict');return None
        if before==1 or outreach_level.current(self.account_execution.db,platform)!=1:return None
        if job is not None:Workbench.level_reset_event(self,job,platform)
        return before

    def level_reset_event(self,job,platform):
        from . import outreach_level
        self.event(job,'step',LEVEL_RESET_EVENT.format(label=platform_label(platform),daily=outreach_level.LEVELS[platform][0].daily));self.persist(job)

    async def set_outreach_level(self,platform,body):
        """12-02 猎聘第 3b 批 Task 7：管理员把某平台的首聊级别调低或锁定／解锁（POST /api/outreach-level/<平台>，{"level":2,"locked":true}，两项至少给一项）。
        不能调高、不能调到表外（outreach_level.set_level 拒绝）；没有级别表的平台拒绝（12-03 起 BOSS 也有级别表）。只改本机记录，执行器下一次取上限时生效，不碰页面。"""
        from . import outreach_level
        if platform not in outreach_level.LEVELS:raise ValueError(f'{platform_label(platform)} 没有分级首聊额度')
        level,locked,raise_=body.get('level'),body.get('locked'),body.get('raise') is True   # 12-03：显式 "raise": true 才能调高
        if (level is None and locked is None) or (locked is not None and not isinstance(locked,bool)):raise ValueError(f'请给出要调到的级别（level，1 到 {len(outreach_level.LEVELS[platform])} 的整数）或是否锁定（locked，true／false），至少一项')
        outreach_level.set_level(self.db,platform,level,locked,raise_=raise_)
        return {'platform':platform,**outreach_level_view(self.db,platform)}

    async def set_common_greetings(self,body):
        """12-26 管理员：保存猎聘的通用首聊语（POST /api/first-contact-greetings/liepin，{"main":"…","alternates":["…"]}）。只改本机记录，下一次首聊生效，不碰页面。"""
        from . import liepin_greetings
        return liepin_greetings.save(self.db,body)

    async def account_task_action(self,task_id,body):
        action=body.get('action')
        member=next((m for m in self.account_execution.members() if m['id']==task_id),None)
        if action=='keep_session':
            if self.preflight_task and not self.preflight_task.done():raise ValueError('环境与执行器核验进行中，请等待完成')
            if not member:raise ValueError('尚未绑定账号任务')
            platform=task_platform(self.db,task_id);env=adapter_for(platform).environment_id
            current=busy_on(self,platform)
            if current:
                if not current.get('account_runner'):raise ValueError('浏览器被其他任务占用')
                return {'id':current['id'],'environment_id':env}
            ids=list(dict.fromkeys(cid for m in platform_members(self.account_execution,env) if m['status']!='stopped' for cid in m['case_ids']))
            if not ids:raise ValueError('没有需要保留会话的任务')
            result=await self.create({'mode':ACCOUNT_RUNNER_MODES[platform],'params':{'case_ids':ids,'continuous':True,'new_contacts':False}},internal=True)
            owner=self.jobs[result['id']];owner.update(account_runner=True,task=runner_task(platform,'招聘账号执行器 · 会话待机',' · 会话待机'))
            self.inherit_selection_recovery(owner,ids)
            self.persist(owner);return {**result,'environment_id':env}
        if action in ('allow_outreach_with_isolation','defer_failed_chat'):
            held=Workbench.handover_blocker(self,task_platform(self.db,task_id))  # 12-12：这两项会整份写岗位
            if held:raise StartBlocked(held,'account_handover_in_progress')
        if action == 'allow_outreach_with_isolation':
            cid, chat_id = body.get('case_id'), body.get('chat_id')
            if not member or member['status']!='paused' or cid not in member['case_ids']:
                raise ValueError('只允许在暂停的关联岗位中设置开聊例外')
            case=self.cases.load(cid)
            if not chat_id or chat_id not in case.get('deferred_chat_ids',[]):
                raise ValueError('目标会话不在隔离列表中')
            approved=case.setdefault('outreach_isolation_exceptions',[])
            if chat_id not in approved:
                approved.append(chat_id)
                self.cases.audit(case,'outreach_isolation_exception',chat_id=chat_id,
                                 reason='管理员允许该岗位新增开聊，原会话保持隔离')
            return {'status':'allowed'}
        if action == 'defer_failed_chat':
            if not member or member['status']!='paused':
                raise ValueError('请先暂停任务再隔离原失败会话')
            matches=[]
            for cid in member['case_ids']:
                latest=max((r for r in self.jobs.values() if cid in r.get('selection_recovery',{})),
                           key=lambda r:r['selection_recovery'][cid]['updated_at'],default=None)
                if latest:
                    record=latest['selection_recovery'][cid]
                    if record['status']=='blocked':matches.append((cid,latest,record))
            if len(matches)!=1:raise ValueError('无法唯一确定当前阻塞事件')
            cid,run,record=matches[0]
            chat_id=record.get('last_failed_chat_id')
            if record.get('failures')!=[chat_id] or not re.fullmatch(r'[1-9]\d*-\d+',chat_id or '') or record.get('diagnostics',{}).get('reason') not in ('header_name_unverified','header_identity_unverified','identity_ambiguous'):
                raise ValueError('当前异常缺少单一明确的失败会话，不能隔离')
            case=self.cases.load(cid)
            case['deferred_chat_ids']=list(dict.fromkeys([*case.get('deferred_chat_ids',[]),chat_id]))
            case.setdefault('deferred_chat_since',{}).setdefault(chat_id,time.time())
            case.setdefault('deferred_chat_next_at',{}).setdefault(chat_id,time.time()+jitter(900))  # 按这条会话自己的时间退避重查
            self.cases.audit(case,'failed_chat_deferred',reason='隔离未核验会话，暂停该岗位新增开聊')
            record.update(status='deferred',updated_at=time.time(),reason='原失败会话已隔离，其他会话仍需逐条核验')
            self.persist(run)
            return {'status':'deferred'}
        if action in ('start','resume'):
            try:return await self.start_account_task(task_id)
            except StartBlocked as exc:
                # 只换了执行代码：系统自动验收发布，通过后恢复这个任务；内容有不同时照旧报错交给管理员。
                if exc.code=='release_changed' and self.request_auto_release(task_id,'admin_resume',admin=True):
                    # 12-09 管理员看到原提示以为没成功：先说已经在做什么、要等多久、要不要再点，原因放后面。
                    raise StartBlocked('已开始自动验收发布，约 3–5 分钟后任务自动恢复，不需要再点。原因：只换了执行代码、内容未变，按发布规则要先重新验收；进度可在 Agent 工作空间查看',exc.code) from None
                raise
        if action not in ('pause','stop') or not member:raise ValueError('账号任务操作不合法')
        return self.account_execution.set_task(task_id,member['case_ids'],'paused' if action=='pause' else 'stopped',
                                               actor='admin',reason=str(body.get('reason') or 'manual')[:200])

    def run_blocker(self, mode, *, internal=False, platform='boss'):
        """11-28 警告后降强度 Fix round 1：在平台上开始一次运行前的账号级闸，返回 (代号, 说明) 或 None。管理员登录、打开浏览器不拦。
        硬风控冷静期内一律不运行；账号执行器自己的启动（internal，时段、休息由执行器循环自己等）只看冷静期；
        其余单次运行（只读同步、读推荐、绑定、代办、探索）还要在执行时段上限内（不管任务有没有时段设置），且执行器不在休息。
        11-29 猎聘第 2 批：冷静期、休息按平台各自看；BOSS 的调用形状与文字不变。"""
        if mode in ('login','browser_open'):return None
        boss=platform=='boss';label=platform_label(platform)
        cooling=Workbench.risk_cooldown(self) if boss else Workbench.risk_cooldown(self,platform=platform)
        if cooling:return 'platform_risk_cooldown',f'没有在 {label} 上执行：'+platform_cooldown_text(cooling,platform)
        if internal:return None
        if boss and mode=='boss_contact' and account_incident.limited(self.account_execution.db):return 'low_speed',f'没有在 {label} 上执行：账号异常恢复后的低速期内不首聊，低速期结束后再试'
        from .task_policy import window_status_for
        window=window_status_for(platform,{'enabled':False})  # 11-30 按平台取执行时段上限
        # 12-06 管理员：岗位维护的代办运行（读职位列表、绑定、读 JD）任何时候都可以，不看执行时段；休息照旧。
        if not window['allowed'] and mode not in MAINTENANCE_RUN_MODES:return 'outside_window',f'没有在 {label} 上执行：'+window['reason']
        rest=self.account_execution.duty_rest() if boss else self.account_execution.duty_rest(env=adapter_for(platform).environment_id)
        if rest:return 'resting',f'没有在 {label} 上执行：执行器休息中（约 {max(1,round((rest-time.time())/60))} 分钟后结束），休息期间不操作网站，请稍后再试'
        return None

    def boss_run_blocker(self, mode, *, internal=False):
        """run_blocker(..., platform='boss') 的别名（诊断、页面探查等按名字调用）。"""
        return Workbench.run_blocker(self,mode,internal=internal,platform='boss')

    def _gate_boss_run(self, mode, params, *, internal, definition=None, platform='boss'):
        """在平台上开始一次运行前的闸（名字沿用 BOSS；platform 为运行所属平台，BOSS 的调用形状不变）。"""
        from .logbook import log
        blocked=Workbench.boss_run_blocker(self,mode,internal=internal) if platform=='boss' else Workbench.run_blocker(self,mode,internal=internal,platform=platform)
        if blocked and blocked[0]=='platform_risk_cooldown':
            log('state',type='platform_risk_cooldown',step='run_refused',mode=mode,actor='system' if internal else 'admin',reason='platform_risk_cooldown')
            raise StartBlocked(blocked[1],blocked[0])
        # 旧的“持续自动沟通”运行不经过账号任务的风险确认、每小时首聊上限、批次间隔和定时休息：只允许只读同步，其余请走账号任务。
        legacy=mode in ACCOUNT_RUNNER_MODES.values() and not params.get('read_only') or mode=='automation_task' and not params.get('explore_only')
        if legacy and not internal:
            log('state',type='run_refused',mode=mode,actor='admin',reason='account_task_required')
            raise StartBlocked('没有启动：自动沟通（收件、回复、首聊）只由账号任务运行，请在任务页启动或继续对应的账号任务；这里只支持只读同步','account_task_required')
        if blocked:raise ValueError(blocked[1])

    async def create(self, body, *, internal=False):
        if body.get('mode')=='automation_task' and body.get('params',{}).get('account_managed') is True and not body.get('params',{}).get('explore_only'):
            definition=self.definitions.get(body.get('task_id'))
            from .scenarios import is_sourcing, scenario_for_engine
            if is_sourcing(definition['config']['engine']):
                if not has_adapter(scenario_for_engine(definition['config']['engine'])['platform']):
                    raise ValueError(UNREGISTERED_SCENARIO)
                return await self.start_account_task(definition['id'])
        # 11-29 猎聘第 2 批 Task 3：只和待建运行同一平台的运行（以及与所有平台冲突的通用网页运行）互斥；通用网页运行和任何活动运行互斥。
        pending={'mode':body.get('mode','explore'),'params':body.get('params') if isinstance(body.get('params'),dict) else {}}
        if pending['mode']=='automation_task':
            try:pending['task_snapshot']={'config':self.definitions.get(body.get('task_id'))['config']}
            except (FileNotFoundError,KeyError,TypeError,ValueError):pass
        handover=Workbench.handover_blocker(self,job_platform(pending))
        if handover:raise StartBlocked(handover,'account_handover_in_progress')
        if not internal and pending['mode'] in ('boss_recommend','boss_contact',*ACCOUNT_RUNNER_MODES.values()):
            # 终审 M-5：岗位还没在新账号里重新绑定职位时，管理员对它的单次运行（读推荐、首聊、只读同步等）不开始：页面上是新账号，旧职位地址打不开或对不上。
            ids=pending['params'].get('case_ids') or [pending['params'].get('case_id')]
            for cid in ids if isinstance(ids,list) else []:
                try:stale=isinstance(cid,str) and bool(self.db.get('case',cid).get('needs_rebind'))
                except (FileNotFoundError,KeyError,ValueError):stale=False
                if stale:raise ValueError('账号已交接，请先在新账号里重新绑定职位')
        if busy_on(self,job_platform(pending)) and not body.get("allow_queue",False):
            raise ValueError("已有任务在运行，请先完成或停止该任务")
        runner_modes=tuple(v for k,v in ACCOUNT_RUNNER_MODES.items() if has_adapter(k) and v not in BOSS_MODES)+tuple(v for k,v in ERRAND_MODES.items() if has_adapter(k))
        if body.get("mode") not in ("browser_open", "login", "boss_contact", "boss_recommend", "boss_autopilot", "boss_errand", *runner_modes) and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            raise ValueError("尚未配置模型凭据，请在启动终端设置 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN 后重启工作台")
        mode = body.get("mode", "explore")
        if mode not in ("explore", "replay", "automation_task", *BOSS_MODES, *runner_modes):
            raise ValueError("未知执行方式")
        params = body.get("params", {} if mode in ("login","browser_open") else None)
        if not isinstance(params, dict):
            raise ValueError("参数必须为对象")
        recipe = None
        if mode == "automation_task":
            definition = self.definitions.get(body.get('task_id'))
            params = {'explore_only': params.get('explore_only',False)}
            if type(params['explore_only']) is not bool: raise ValueError('探索选项必须为布尔值')
            from .scenarios import is_sourcing, scenario_for_engine
            if is_sourcing(definition['config']['engine']) and not has_adapter(scenario_for_engine(definition['config']['engine'])['platform']):
                raise ValueError(UNREGISTERED_SCENARIO)
            scene_platform=scenario_for_engine(definition['config']['engine'])['platform'] if is_sourcing(definition['config']['engine']) else None
            if scene_platform and (scene_platform!='boss' or not (adapter_for(scene_platform).writes_enabled and adapter_for(scene_platform).outreach_enabled)):
                # 11-29 猎聘第 2 批 Task 9：只读接入的平台不跑非托管的寻访运行（探索会由模型在页面上自行点选），只由账号任务运行；
                # 12-01 第 3a 批 Task 7：可写不首聊的平台（猎聘）同样只由账号任务运行。
                # 12-02 第 3b 批 Task 8：猎聘放开首聊后仍只由账号任务运行（原来的闸只看开关，开关一开探索就会放行，且猎聘不过下面的 BOSS 运行闸）；BOSS 照旧。
                A=adapter_for(scene_platform)
                raise ValueError(f'{platform_label(scene_platform)}只能在任务页启动账号任务（{"收件、回复与首聊" if A.writes_enabled and A.outreach_enabled else "收件与回复，不首聊" if A.writes_enabled else "读取沟通列表、回执与额度"}）；不支持探索或非托管运行')
            if definition['config']['engine']=='boss_sourcing':
                selected=[self.cases.load(cid) for cid in definition['config']['case_ids']]
                if len({c['job']['label'] for c in selected})!=len(selected): raise ValueError('同名岗位无法可靠分流，请先区分岗位名称')
            task = definition['config']['goal']
            if definition['config']['engine']=='boss_sourcing':Workbench._gate_boss_run(self,mode,params,internal=False)
            if self.preflight_task and not self.preflight_task.done(): raise ValueError('环境测试进行中，请等待结果')
        elif mode == "explore":
            category, count = params.get("category"), params.get("max_items")
            if category not in ("Poetry", "Travel", "Mystery") or type(count) is not int or not 1 <= count <= 5:
                raise ValueError("请选择有效分类与数量（1–5 本）")
            task = body.get("task", BOOK_TASK)
            if not isinstance(task, str) or not task.strip() or len(task) > 3000:
                raise ValueError("请输入任务描述（最多 3000 字）")
        elif mode in ACCOUNT_RUNNER_MODES.values():
            ids=params.get('case_ids',[params.get('case_id','')])
            if not isinstance(ids,list) or not 1<=len(ids)<=20 or len(set(ids))!=len(ids) or any(not isinstance(i,str) for i in ids):
                raise ValueError('请选择1至20个不重复的岗位')
            selected=[self.cases.load(i) for i in ids]
            case=selected[0];runner_platform=job_platform({'mode':mode})
            if len({c['job']['label'] for c in selected})!=len(selected):
                raise ValueError('同名岗位无法从可见会话可靠分流，请先区分岗位名称')
            if runner_platform=='boss' and any(not c['job']['snapshot'] for c in selected):
                raise ValueError('请先绑定正式岗位')
            # 11-29 猎聘第 2 批 Task 9：猎聘岗位绑定的是平台上正在发布的职位（platform_job），不读 JD。
            if runner_platform!='boss' and any(c.get('platform')!=runner_platform or (c.get('platform_job') or {}).get('platform')!=runner_platform for c in selected):
                raise ValueError(f'请先绑定{platform_label(runner_platform)}职位')
            for key in ('read_only','continuous','new_contacts'):
                if key in params and type(params[key]) is not bool:
                    raise ValueError('自动沟通参数必须为布尔值')
            params = {'case_id':case['id'], 'read_only':params.get('read_only',False),
                      'continuous':params.get('continuous',True),'new_contacts':params.get('new_contacts',True)}
            if len(ids)>1:params['case_ids']=ids
            if params['read_only']:
                params.update(continuous=False,new_contacts=False)
            Workbench._gate_boss_run(self,mode,params,internal=internal,platform=runner_platform)
            if not params['read_only'] and any(not c.get('autonomy',{}).get('enabled') for c in selected):
                raise ValueError('请先启用本岗位自动沟通')
            task = runner_task(runner_platform,'从沟通菜单同步历史，自动首聊、跟进与索要简历；完整记录判断和回执')
        elif mode == "boss_recommend":
            Workbench._gate_boss_run(self,mode,params,internal=False)
            case = self.cases.load(params.get("case_id", ""))
            if not case["job"]["snapshot"]:
                raise ValueError("请先绑定正式岗位")
            review = params.get("review", False)
            if type(review) is not bool:
                raise ValueError("审阅方式不合法")
            params = {"case_id": case["id"], "review": review}
            task = "读取普通推荐并逐条审阅首聊" if review else "按本岗位条件读取普通推荐；不联系候选人、不调用模型"
        elif mode == "boss_contact":
            Workbench._gate_boss_run(self,mode,params,internal=False)
            case = self.cases.load(params.get("case_id", ""))
            candidate = self.cases.candidate(case, params.get("candidate_id"))
            message = self.cases.preview(case, candidate["id"], params.get("message_id"))
            if message["status"] not in ("draft", "approved"):
                raise ValueError("草稿已失效或已处理，请重新查看")
            if message["intent"] != "first_contact":
                raise ValueError("首次联系入口只接受首聊草稿")
            valid_message(message["text"])
            params = {"case_id": case["id"], "candidate_id": candidate["id"], "message_id": message["id"]}
            task = "核对当前岗位和目标候选人，顾问确认后仅发送一条消息"
        elif mode == "boss_bind":
            Workbench._gate_boss_run(self,mode,params,internal=False)
            params = {"job_url": validate_job_url(params.get("job_url", ""))}
            task = "读取已建 BOSS 岗位并生成寻访计划与开聊草稿"
        elif mode == "boss_errand":
            # 浏览器代办（browser_errands）：读取 BOSS 岗位列表、绑定岗位；参数在代办记录里，绑定前已核对凭据。
            Workbench._gate_boss_run(self,mode,params,internal=False)
            params = {}
            task = "执行排队的 BOSS 浏览器代办：读取已发布岗位、绑定所选岗位"
        elif mode in ERRAND_MODES.values():
            # 11-29 猎聘第 2 批 Task 9b 裁定 R3：BOSS 以外平台的直接代办（只读：读职位列表、绑定职位），与 boss_errand 过同一道账号级闸（按该平台）。
            errand_platform = job_platform({'mode': mode})
            Workbench._gate_boss_run(self,mode,params,internal=False,platform=errand_platform)
            params = {}
            task = f"执行排队的{platform_label(errand_platform)}浏览器代办（只读）：读取正在发布的职位、绑定所选职位"
        elif mode in ("browser_open", "login"):
            # 11-29 猎聘第 2 批：登录、打开浏览器可指定已注册的平台（params.platform）；BOSS 不带参数，与原来相同。
            target = params.get("platform") or "boss"
            if not isinstance(target, str) or not has_adapter(target):
                raise ValueError("该平台尚未接入")
            params = {} if target == "boss" else {"platform": target}
            task = ("打开并保留执行浏览器，不启动候选人沟通" if mode == "browser_open" else
                    "在独立浏览器中登录 BOSS 直聘，并打开拟试跑的已建岗位" if target == "boss" else f"在独立浏览器中登录{platform_label(target)}招聘者账号")
        else:
            recipe = self.recipe(body.get("recipe"))
            params = recipe.validate_params(params)
            task = recipe.goal
        job = {"id": uuid.uuid4().hex, "created": time.time(), "status": "queued", "mode": mode,
               "preserve_preflight": mode in ("boss_contact", "boss_recommend"),
               "params": params, "task": task, "recipe": body.get("recipe"), "events": [],
               "result": None, "error": None, "interaction": None, "page": None,
               "screenshot_at": None, "draft": None, "saved_recipe": None, "pause_requested": False}
        if mode == 'automation_task':
            if body.get('resume_from'):
                previous=self.jobs.get(body['resume_from'])
                if not previous or previous.get('task_id')!=definition['id'] or previous['status'] in ACTIVE: raise ValueError('续接来源任务不匹配或仍在运行')
                job['resume_from']=previous['id']
            job.update(task_id=definition['id'],task_snapshot=copy.deepcopy(definition))
            if definition['config']['engine']=='boss_sourcing':
                job['case_config_snapshots']={cid:view_config(self.cases.load(cid)) for cid in definition['config']['case_ids']}
        platform=job_platform(job);boss_environment=platform is not None
        job['environment_id']=adapter_for(platform).environment_id if boss_environment else 'task:'+str(job.get('task_id',job['id']))
        job['environment_label']=environment_label(platform) if boss_environment else '独立网站任务环境'
        self.jobs[job["id"]] = job
        self.persist(job)
        self.gates[job["id"]] = asyncio.Event()
        self.gates[job["id"]].set()
        self.tasks[job["id"]] = asyncio.create_task(self.execute(job, recipe))
        return {"id": job["id"]}

    async def checkpoint(self, job):
        # 本次运行已遇到平台风险提示：任务已暂停，任何安全点和页面动作都不再继续（提示消失也不继续）。
        if job.get('platform_risk_notice'):raise PlatformRiskNotice(job['platform_risk_notice']['text'])
        if job.get("pause_requested"):
            job["status"] = "paused"
            self.persist(job)
            await self.gates[job["id"]].wait()
        # 12-02：已结束的运行（保留了浏览器）可能被别的检查借用浏览器，页面动作照样经这里；只把还在进行的运行写成 running，
        # 不把已结束的运行复活成“运行中”（否则 busy 一直挡住该平台的任务恢复，也取消不了）。
        if job["status"] in ACTIVE and job["status"] not in ("waiting", "compiling"):
            job["status"] = "running"

    async def question(self, job, kind, prompt):
        job["status"] = "waiting"
        interaction = {"id": uuid.uuid4().hex, "kind": kind, "prompt": prompt}
        job["interaction"] = interaction
        future = self.loop.create_future()
        self.answers[job["id"]] = future
        self.event(job, "human", prompt)
        try:
            return await future
        finally:
            self.answers.pop(job["id"], None)
            job["interaction"] = None
            if job["status"] == "waiting":
                job["status"] = "running"
            self.persist(job)

    async def start_browser(self,job,session):
        deadline=time.monotonic()+270
        warned=False
        license_retries=0
        try:
            while True:
                try:
                    await session.start()
                    if warned: self.event(job,'browser_ready','浏览器名额已释放，继续核验环境和登录状态')
                    return
                except Exception as exc:
                    if type(exc).__name__!='CloakBrowserLicenseError':raise
                    if 'session limit' not in str(exc).lower():
                        # 容器刚重建时授权校验可能瞬间失败，许可证本身有效、名额也空着。
                        # 有限次随机退避重试；仍失败再按原样报错，不无限重试。
                        if license_retries>=BROWSER_LICENSE_RETRIES:raise
                        license_retries+=1
                        await session.close()
                        self.event(job,'step',f'浏览器授权校验暂未通过，稍后重试（{license_retries}/{BROWSER_LICENSE_RETRIES}）')
                        await asyncio.sleep(jitter(8))
                        continue
                    await session.close()
                    if time.monotonic()>=deadline:
                        job['failure_kind']='browser_capacity'
                        raise ValueError('浏览器会话名额仍被占用；请关闭其他设备或环境中的 CloakBrowser 后恢复任务') from None
                    job.update(status='waiting',interaction={'kind':'browser_capacity','id':uuid.uuid4().hex,
                        'prompt':'浏览器许可名额已占用，正在等待释放。若其他设备或环境正在使用 CloakBrowser，请先关闭其中的浏览器。当前任务尚未开始业务操作。'})
                    job['capacity_wait']={'since':job.get('capacity_wait',{}).get('since',time.time()),'next_retry_at':time.time()+15}
                    if not warned:
                        self.event(job,'browser_capacity','等待浏览器会话名额释放；保留当前任务')
                        warned=True
                    self.persist(job)
                    await asyncio.sleep(15)
        finally:
            job.pop('capacity_wait',None)
            if job.get('interaction',{} ) and job['interaction']['kind']=='browser_capacity':job['interaction']=None
            if job['status']=='waiting':job['status']='running'
            self.persist(job)

    async def execute(self, job, recipe):
        try:
            async with self.execution_slots.hold(job_platform(job)):
                await self._execute(job,recipe)
            if job.get('mode')=='boss_errand' or job.get('mode') in ERRAND_MODES.values():
                # 运行期间新登记的浏览器代办不能被丢下：浏览器空闲就再起一次（browser_errands.after_run 有上限与时段判断）。
                from . import browser_errands
                try:await browser_errands.after_run(self,job)
                except Exception as exc:logging.getLogger("cloakup").warning("浏览器代办续跑失败：%s",exc)
        except asyncio.CancelledError:
            if job.get('status') in ('queued','cancelling'):
                job.update(status='cancelled',finished=time.time(),interaction=None)
                self.persist(job);self.tasks.pop(job['id'],None);self.gates.pop(job['id'],None)
            raise

    async def _execute(self, job, recipe):
        is_platform = job['mode']=='automation_task'
        # 11-29 猎聘第 2 批 Task 3：运行所属平台（已注册的寻访平台）各自持有一个保留的浏览器会话；None 为通用网页运行。
        platform = job_platform(job)
        is_boss = platform=='boss'
        # 11-29 Fix round 2：账号级闸在轮到这次运行时再查一次（排队期间可能来了硬风控、执行器进入休息或出了执行时段）。
        # 被拦就到此结束：不启动浏览器、不操作页面，写明原因；不是页面或执行器出错，不排自动重启，也不生成“任务异常”待办（冷静期另有风险待办）。
        blocked = (Workbench.boss_run_blocker(self,job['mode'],internal=bool(job.get('account_runner'))) if is_boss else
                   Workbench.run_blocker(self,job['mode'],internal=bool(job.get('account_runner')),platform=platform) if platform else None)
        if not blocked and platform:
            handover=Workbench.handover_blocker(self,platform)  # 12-12：排队期间开始了账号交接
            if handover:blocked=('account_handover',handover)
        if blocked:
            from .logbook import log
            if blocked[0]=='platform_risk_cooldown':log('state',type='platform_risk_cooldown',step='run_refused',stage='execute',run_id=job['id'],mode=job['mode'],actor='system',reason='platform_risk_cooldown')
            else:log('state',type='run_refused',stage='execute',run_id=job['id'],mode=job['mode'],actor='system',reason=blocked[0])
            self.event(job,'step','这次运行没有开始：'+blocked[1]+'；未启动浏览器、未操作页面，需要时请在条件满足后重新发起')
            job.update(status='failed',error=job['events'][-1]['message'],error_class={'level':'item','code':blocked[0]},interaction=None,pause_requested=False,finished=time.time())
            self.persist(job);self.tasks.pop(job['id'],None);self.gates.pop(job['id'],None)
            return
        held = self.session_for(platform) if platform else None
        reuse = platform is not None and self.browser_alive(held)
        session = held if reuse else WebSession(self, job)
        self.active_sessions[job['id']]=session
        if reuse:
            session.job = job
            session.last_obs = None
            session._observed_frames = {}
        job["status"] = "running"
        self.event(job, "start", f"正在复用已打开的 {platform_label(platform)} 浏览器窗口" if reuse else "正在启动本机浏览器，首次启动可能需要下载浏览器")
        cfg = AgentConfig(allowed_domains=["books.toscrape.com"], trace_dir=None)
        async def confirm(prompt):
            return bool(await self.question(job, "confirm", prompt))
        async def ask(prompt):
            return str(await self.question(job, "reply", prompt))
        try:
            # 只读接入的平台（猎聘）不做回复决策，不需要参考计划，也就不调模型生成（11-29 第 2 批 Task 9）。
            if job.get('account_runner') and (not platform or adapter_for(platform).writes_enabled):
                for member in platform_members(self.account_execution,adapter_for(platform).environment_id) if platform else self.account_execution.members():
                    if member['status']!='running':continue
                    definition=self.definitions.get(member['id'])
                    if not definition['config'].get('plan') and not any(p['task_id']==member['id'] and not p.get('stale') for p in self.task_plan_records()):
                        job['autopilot_stage']='planning'
                        self.event(job,'planning','正在生成任务参考计划，尚未进行页面操作')
                        await self.generate_definition_plan(member['id'])
            if is_platform:
                self.phase(job,'readiness','正在检查执行环境')
                ready=self.latest_readiness()
                if not ready or not ready.get('fresh'):
                    report={'id':uuid.uuid4().hex,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[],'run_id':job['id']}
                    self.db.put('readiness',report['id'],report)
                    await preflight(self,report)
                    ready=self.latest_readiness()
                job['readiness_id']=ready['id']
                if not ready.get('fresh'): raise ValueError('环境测试未通过，请到环境检查查看失败项；业务操作尚未开始')
            # Keep authenticated BOSS sessions in the same live context across
            # login, read and review jobs. Session cookies need not survive a
            # complete Chromium shutdown even with a persistent profile.
            if not reuse:
                # 本平台保留的旧会话（已失效）关掉；通用网页运行不保留会话，开始前关掉所有平台保留的会话（只有 BOSS 时与原来相同）。
                for key in ([platform] if platform else list(self.sessions)):
                    old = self.sessions.pop(key, None)
                    if old is not None:
                        await old.close()
                if platform:
                    self.sessions[platform] = session
                await self.start_browser(job,session)
            if is_platform:
                job['result']=await run_task(self,job,session,TracedAgent,confirm,ask)
                job['status']='succeeded' if job['result']['success'] else 'failed'
                job['error']=None if job['result']['success'] else job['result']['summary']
                self.phase(job,'result',job['result']['summary'])
            elif job['mode']=='browser_open':
                if session.page.url in ('about:blank',''):
                    await session.navigate('https://www.zhipin.com/web/chat/index' if is_boss or not platform else adapter_for(platform).chat_url)
                job['result']={'success':True,'summary':'执行浏览器已打开并保持；未启动自动联系。登录状态将在实际任务中核验。'}
                job['status']='succeeded'
            elif job["mode"] == "login":
                await session.navigate("https://www.zhipin.com/" if is_boss or not platform else adapter_for(platform).chat_url)
                reply = await self.question(job, "reply", "请在独立的 BOSS 浏览器窗口手动完成登录，并进入招聘者端、打开拟试跑的已创建岗位。完成后在这里回复；也可以直接在聊天中告诉我已登录。等待期间不会调用 AI 或采集登录画面。"
                                            if is_boss or not platform else f"请在独立的 {platform_label(platform)} 浏览器窗口手动完成登录，并进入招聘者端。完成后在这里回复；也可以直接在聊天中告诉我已登录。等待期间不会调用 AI 或采集登录画面。")
                obs = await session.observe(False)
                from . import account_handover as ah
                if platform and ah.waiting_login(self.db,platform) and ah.logged_in(platform,obs):self.note_platform_login_ok(platform)  # 12-12 账号交接：新账号登录后 → done
                job["result"] = {"success": True, "summary": "已结束手动登录；本机浏览器窗口将保持打开并供后续岗位任务复用。登录权限与岗位可见性将在读取岗位时核验。", "result": {"reply": reply, "page_url": obs.url}}
                job["status"] = "succeeded"
            elif job['mode'] in ACCOUNT_RUNNER_MODES.values():
                result = await run_autopilot(self,job,session)
                job['status'] = result.pop('status')
                job['case_id'] = job['params']['case_id']
                job['result'] = {'success':job['status']=='succeeded','summary':result['summary'],'result':result}
            elif job["mode"] == "boss_recommend":
                case = self.cases.load(job["params"]["case_id"])
                self.event(job, "step", "只读核对普通推荐通道、岗位和学历经验条件")
                pool = await read_recommendations(session, case)
                # Reload before applying a page snapshot, preserving unrelated
                # candidate replies/decisions made during the read.
                case = self.cases.load(case["id"])
                case["recommend_pool"] = {"cards": pool, "filters": case.get("recommend_filters", []), "observed_at": time.time()}
                case["connection_check"] = {"status": "connected", "at": time.time()}
                self.cases.save(case)
                job["case_id"] = case["id"]
                if job["params"]["review"]:
                    result = await run_recommend_review(self, job, session, case, pool)
                    job["status"] = result.pop("status")
                    job["result"] = {"success": job["status"] == "succeeded", "summary": result["summary"], "result": result}
                    job["error"] = result["summary"] if job["status"] == "failed" else None
                else:
                    job["result"] = {"success": True, "summary": f"已读取当前普通推荐页的 {len(pool)} 份资料；未联系任何人，原始资料未发送给模型。", "result": {"case_id": case["id"], "visible_count": len(pool)}}
                    job["status"] = "succeeded"
            elif job["mode"] == "boss_contact":
                result = await run_first_contact(self, job, session)
                job["status"] = result.pop("status")
                job["result"] = {"success": job["status"] == "succeeded", "summary": result["summary"], "result": result}
                job["case_id"] = job["params"]["case_id"]
                job["error"] = result["summary"] if job["status"] == "failed" else None
            elif job["mode"] == "boss_bind":
                outcome = await self.bind_boss_job(job, session, job["params"]["job_url"])
                job["result"] = {"success": True, "summary": outcome["summary"], "result": {"case_id": outcome["case_id"], "job_title": outcome["job_title"]}}
                job["status"] = "succeeded"
            elif job["mode"] == "boss_errand" or job["mode"] in ERRAND_MODES.values():
                from .browser_errands import run_direct
                result = await run_direct(self, job, session)
                job["status"] = result.pop("status")
                job["result"] = {"success": job["status"] == "succeeded", "summary": result["summary"], "result": result}
                job["error"] = result["summary"] if job["status"] == "failed" else None
            elif recipe:
                runner = TracedRunner(self, job, recipe=recipe, session=session, llm=LLM(self.model_client()),
                                      agent_cfg=cfg, confirm=confirm, ask=ask)
                result = await runner.run(job["params"])
                job["result"] = result.to_dict()
                job["status"] = "succeeded" if result.success else "failed"
                job["error"] = result.error
            else:
                agent = TracedAgent(self, job, agent=cfg, session=session, client=self.model_client(), confirm=confirm, ask=ask)
                result = await agent.run(job["task"], "https://books.toscrape.com/", job["params"], BOOK_SCHEMA)
                job["result"] = asdict(result)
                job["status"] = "succeeded" if result.success else "failed"
                job["error"] = None if result.success else result.summary
            self.event(job, "finish", "任务完成" if job["status"] == "succeeded" else "任务未完成，请查看错误与执行记录")
        except asyncio.CancelledError:
            job.update(status='cancelled', error='已释放浏览器席位，资料与任务状态已保留' if job.get('release_requested') else '已由操作员停止')
            self.event(job, "finish", "已停止执行")
        except PlatformRiskNotice as exc:
            # 平台风险提示：任务已暂停（多数在 observe 里已经停下），本次运行到此结束；不排自动重启，待办由 attention 按暂停原因生成。
            self.platform_risk_stop(job,exc.notice)
            job.update(status='failed',error=_risk_stop_error(exc.notice))
        except Exception as exc:
            # 12-24 issue #86：页面适配、代办先报出“登录失效／要求验证”的，与 observe 看到时同样按账号异常停下（管理员自己的登录、打开浏览器会话除外）。
            code=classify(exc)[1] if platform=='boss' and job.get('mode') not in ('login','browser_open') else None
            stopped_access=code in ACCESS_NOTICES.values() and self.access_problem_stop(job,code)
            job["status"] = "failed"
            job['error_trace'] = _exception_frames(exc)
            from .logbook import exception as log_exception
            log_exception('error',exc,run_id=job['id'],mode=job.get('mode'),stage=job.get('autopilot_stage'),
                          case_id=job.get('active_case_id'),account_runner=bool(job.get('account_runner')))
            stopped=[]
            if job.get('account_runner') and not stopped_access:
                # 登录、验证、草稿、授权或凭据类问题重启解决不了：标在运行记录上，待办据此生成；其余由看护有上限地自动重启。
                job['restart_blocked']=error_needs_admin(exc)
                level,code=classify(exc)  # 11-28 第三批 E：带类型的错误把类型记在运行记录上，attention 按类型决定是否生成“任务异常”待办
                if level:job['error_class']={'level':level,'code':code}
                # 11-28 第二批 B：其中登录失效、平台验证、输入框有未发送文字这类页面问题，在成员记录上标明（page_pause），管理员处理好后由系统只读确认并恢复。
                problem=page_problem_of(exc) if job['restart_blocked'] else None
                # 11-29 猎聘第 2 批 Task 3：执行器出错只暂停它自己平台的成员，另一个平台的执行器照常运行。
                for member in platform_members(self.account_execution,adapter_for(platform).environment_id) if platform else self.account_execution.members():
                    if member['status']=='running':
                        last=(member.get('history') or [{}])[-1]
                        stopped.append((member['id'],time.time()-last.get('at',0)>=RESTART_HEALTHY_SECONDS))
                        item=self.account_execution.set_task(member['id'],member['case_ids'],'paused',reason=f'executor_error:{type(exc).__name__}')
                        # 12-02 猎聘第 3b 批 Task 7：有级别表的平台在首聊阶段出错暂停，把阶段记在这条状态历史上（级别评定据此不升级；存库，重启后仍在）。BOSS 不记。
                        if first_contact_pause(platform,job):item['history'][-1]['stage']='first_contact';self.account_execution.db.put('account_task',item['id'],item)
                        if problem:
                            item['page_pause']={'reason':problem,'at':item['history'][-1]['at'],'run_id':job['id']};self.account_execution.db.put('account_task',item['id'],item)
            message = ("CloakBrowser 授权未通过，请检查容器许可证配置与网络连接。"
                       if type(exc).__name__ == "CloakBrowserLicenseError" else _risk_stop_error(access_notice(code)) if stopped_access else f"{type(exc).__name__}: {str(exc)[:1200]}")
            self.event(job, "error", message)
            job["error"] = job["events"][-1]["message"]
            # 12-04：浏览器在空闲时断开（browser_closed_idle）没有进行中的操作，重启后不跑只读核对轮。
            closed=classify(exc)==('item','browser_closed_idle')
            for tid,healthy in ([] if job.get('restart_blocked') or not auto_restart_enabled() else stopped):
                self.plan_auto_restart(tid,type(exc).__name__,healthy=healthy,job=job,browser_closed=closed)
        finally:
            terminal = job["status"]
            keep_open = platform is not None and not job.get('release_requested') and terminal != 'cancelled' and self.browser_alive(session)
            if not keep_open:
                job["status"] = "closing"
                self.persist(job)
                cleanup = asyncio.create_task(session.close())
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                if platform and self.sessions.get(platform) is session:
                    self.sessions.pop(platform, None)
            if self.active_sessions.get(job['id']) is session: self.active_sessions.pop(job['id'], None)
            job['browser_kept_open'] = keep_open
            job.update(status=terminal, interaction=None, pause_requested=False, finished=time.time())
            self.persist(job)
            self.tasks.pop(job["id"], None)
            self.gates.pop(job["id"], None)

    async def bind_boss_job(self, job, session, job_url, case_id=None, encrypt_id=None):
        """读取已建岗位 JD、建岗位档案、生成计划草稿；boss_bind 与浏览器代办（browser_errands）共用。

        encrypt_id：建档前核对读到的地址仍是所选岗位（否则不建档，重试也不会多出一份）；case_id：接着用上次只建了档的半成品。"""
        self.event(job, "step", "正在读取已建岗位的完整 JD")
        snapshot = await read_job(session, job_url)
        if encrypt_id is not None:
            from urllib.parse import parse_qs, urlparse
            if (parse_qs(urlparse(snapshot.get("source_url") or "").query).get("encryptId") or [None])[0] != encrypt_id:
                raise SourcingError("读到的岗位地址里没有所选岗位的岗位标识（地址缺少或换了岗位），未建岗位档案")
        case = self.cases.load(case_id) if case_id else self.cases.create(snapshot["source_url"], snapshot["title"])
        self.cases.bind_job(case, snapshot)
        if job.get("mode") == "boss_bind":
            job["case_id"] = case["id"]
        self.event(job, "thinking", "AI 正在区分必备与加分条件，并起草话术和后续问题")
        plan = await prepare_plan(LLM(self.model_client()), snapshot)
        case.update(greeting_draft=plan["greeting"], search_plan=plan, stage="plan_review")
        self.cases.save(case)
        unattached = self.definitions.import_cases([case])
        summary = "岗位已绑定，寻访计划与话术草稿已生成；平台内容未修改。"
        if unattached:
            summary += "该网站与场景的寻访任务已启用验证后发布，新岗位需在该任务的草案中加入并发布后才参与寻访。"
        return {"case_id": case["id"], "job_title": snapshot["title"], "summary": summary}

    def create_platform_case(self, task_id, body):
        """11-29 猎聘第 2 批 Task 9（A9）：从最近一次读到的平台职位（浏览器代办读的职位列表，boss_job_list/<平台>）给该平台的寻访任务建一个岗位。
        沿用 CaseStore.create；岗位名取职位名，岗位明确记为该平台（A8）。不读 JD、不调模型、不碰页面；绑定职位另走浏览器代办（/api/boss/jobs/bind）。
        只读接入平台的任务本批不纳入验证后发布（R1），岗位直接并入任务。BOSS 任务仍走原来的读 JD 绑定。"""
        from .scenarios import is_sourcing, scenario_for_engine
        platform_of_task=lambda d:scenario_for_engine(d['config'].get('engine'))['platform'] if is_sourcing(d['config'].get('engine')) else None
        if task_id is None:
            # 11-30 上线现场：岗位页“新增岗位”选平台来源时不要求先有任务（任务须至少 1 个岗位，原来只能在任务里建，第一个任务建不出来）。
            # 有本平台的任务就照旧并入它（同一平台同一场景只有一个任务）；没有就留着，建任务时选上。
            platform=body.get('platform') if isinstance(body,dict) else None
            if not isinstance(platform,str) or platform=='boss' or not has_adapter(platform):raise ValueError('该平台不从平台职位列表建岗位')
            definition=next((d for d in self.definitions.list() if platform_of_task(d)==platform),None);task_id=definition['id'] if definition else None
        else:
            definition=self.definitions.get(task_id);platform=platform_of_task(definition)
            if not platform or platform=='boss' or not has_adapter(platform):raise ValueError('该任务不从平台职位列表建岗位')
        from .browser_errands import latest
        doc=latest(self.db,platform) or {};eid=body.get('encrypt_id') if isinstance(body,dict) else None
        job=next((j for j in doc.get('jobs') or [] if isinstance(eid,str) and j.get('encrypt_id')==eid),None)
        if not job or not job.get('title'):raise ValueError('请先刷新职位列表，并从最近一次读取里选择职位')
        if any(c.get('platform')==platform and eid in ((c.get('platform_source') or {}).get('encrypt_id'),(c.get('platform_job') or {}).get('encrypt_id')) for c in self.cases.list()):
            raise ValueError('已用这个职位建过岗位，请在岗位列表里找到它')
        A=adapter_for(platform);title=str(job['title'])[:80]
        case=self.cases.create(getattr(A.jobs,'JOB_LIST_URL',None) or A.chat_url,title)
        case.update(platform=platform,platform_source={'encrypt_id':eid,'title':title,'read_at':doc.get('read_at')})
        self.cases.save(case)
        attached=False
        if definition:
            cfg=copy.deepcopy(definition['config']);cfg['case_ids']=[*cfg.get('case_ids',[]),case['id']]
            try:self.definitions.save({'expected_revision':definition['revision'],'config':cfg},task_id);attached=True
            except ValueError:attached=False
        from .logbook import log
        log('state',type='platform_case_created',platform=platform,task_id=task_id,case_id=case['id'],attached=attached,actor='admin',reason='platform_job_selected')
        label=platform_label(platform)
        summary=(f'已按{label}职位「{title}」建岗位'+('并加入任务' if attached else f'；还没有{label}任务，新建{label}任务时在“关联岗位”里选上它' if not definition else '，但没有直接加入任务（任务已启用验证后发布，岗位要先验收再加入）：请在“岗位与职位绑定”里这个岗位的那一行绑定职位，配置好事实、必须项后，在任务概览用“加入岗位”加入')
                 +f'。接着请绑定这个{label}职位（执行器在安全点重读职位列表核对仍在发布后记下），再启用自动化；没有读 JD、没有调用模型、没有操作网站。')
        return {'case_id':case['id'],'job_label':title,'attached':attached,'summary':summary}

    async def compile(self, job):
        job.update(status="compiling", compile_error=None)
        self.event(job, "compile", "正在把成功的探索记录编译成参数化流程")
        try:
            recipe = await compile_trace(self.directory(job) / "trace", LLM(self.model_client()), recipe_id="books_" + job["id"][:12])
            job["draft"] = recipe.to_dict()
            self.event(job, "compile", "流程草稿已生成，请预览参数与步骤后保存")
        except asyncio.CancelledError:
            job["compile_error"] = "已停止编译，原采集结果仍然保留"
        except Exception as exc:
            self.event(job, "error", f"流程编译失败：{str(exc)[:1000]}")
            job["compile_error"] = job["events"][-1]["message"]
        finally:
            job["status"] = "succeeded"
            self.persist(job)
            self.tasks.pop(job["id"], None)

    async def action(self, jid, body):
        job = self.jobs.get(jid)
        if not job:
            raise ValueError("未找到该运行")
        action = body.get("action")
        if action == 'recover_login':
            if not can_recover_login(job) or self.busy(): raise ValueError('当前任务不能按登录恢复方式继续')
            current=self.definitions.get(job['task_id'])
            if current['revision']!=job['task_snapshot']['revision']: raise ValueError('任务配置已变更，请按新配置重新运行')
            # 11-29 Fix round 2：把旧运行放回队列前过与新建运行同一道账号级闸（冷静期、执行时段上限、执行器休息、只由账号任务运行的自动沟通）。
            if job['mode'] in BOSS_MODES or job['task_snapshot']['config'].get('engine')=='boss_sourcing':Workbench._gate_boss_run(self,job['mode'],job.get('params') or {},internal=False)
            job.setdefault('recoveries',[]).append({'at':time.time(),'reason':job.get('error'),'phase':job['phase']})
            job.update(status='queued',error=None,result=None,interaction=None,pause_requested=False)
            job.pop('finished',None)
            self.gates[jid]=asyncio.Event();self.gates[jid].set()
            self.event(job,'recovery','保留原运行记录，恢复登录前的只读探索')
            self.tasks[jid]=asyncio.create_task(self.execute(job,None))
        elif action in ('takeover','release'):
            if not job.get('account_runner'):raise ValueError('该任务不是账号执行器')
            if action=='takeover':
                job.update(manual_takeover=True,pause_requested=True,status='pausing',takeover_epoch=job.get('takeover_epoch',0)+1)
                self.gates[jid].clear()
                self.event(job,'operator','管理员请求接管，等待当前操作到达安全暂停点')
            else:
                if job['status']!='paused':raise ValueError('请等待执行器完成暂停后再交还')
                job.update(manual_takeover=False,pause_requested=False,status='running')
                session=self.session_for(job_platform(job) or 'boss')
                if session:session.last_obs=None
                self.gates[jid].set()
                self.event(job,'operator','管理员交还，后续动作重新核验页面和会话')
        elif action == "pause":
            if job["status"] not in ("running", "pausing", "paused"):
                raise ValueError("当前任务不能暂停")
            job["pause_requested"] = True
            job["status"] = "pausing"
            self.gates[jid].clear()
        elif action == "resume":
            if job.get('manual_takeover'):raise ValueError('管理员已接管，请使用交还自动化完成核验')
            if job["status"] not in ("paused", "pausing"):
                raise ValueError("任务未暂停")
            job.update(pause_requested=False, status="running")
            self.gates[jid].set()
        elif action == "cancel":
            task = self.tasks.get(jid)
            if not task or job["status"] in ("cancelling", "closing"):
                raise ValueError("任务已结束或正在停止")
            job["status"] = "cancelling"
            task.cancel()
        elif action == "answer":
            interaction, future = job.get("interaction"), self.answers.get(jid)
            if not interaction or interaction["id"] != body.get("interaction_id") or not future or future.done():
                raise ValueError("该请求已处理，请刷新页面")
            value = body.get("value")
            if interaction["kind"] == "confirm" and type(value) is not bool:
                raise ValueError("请确认或拒绝该操作")
            if interaction["kind"] == "reply" and (not isinstance(value, str) or len(value) > 4000):
                raise ValueError("回复需要为文本且不超过 4000 字")
            future.set_result(value)
        elif action == "compile":
            if job["status"] != "succeeded" or job["mode"] != "explore" or self.busy():
                raise ValueError("仅可编译成功的探索记录，且需等待其他任务结束")
            job["status"] = "compiling"
            self.tasks[jid] = asyncio.create_task(self.compile(job))
        elif action == "save":
            if job["status"] != "succeeded" or not job.get("draft"):
                raise ValueError("请先生成流程草稿")
            if job.get("saved_recipe"):
                return {"file": job["saved_recipe"]}
            data = copy.deepcopy(job["draft"])
            name = body.get("name", "按分类采集图书")
            if not isinstance(name, str) or not name.strip() or len(name) > 80:
                raise ValueError("请输入流程名称（最多 80 字）")
            data["name"] = name.strip()
            recipe = Recipe.from_dict(data)
            path = self.root / "recipes" / f"{recipe.id}.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            # Never overwrite a pre-existing user's recipe.
            with path.open("x", encoding="utf-8") as f:
                yaml.safe_dump(recipe.to_dict(), f, allow_unicode=True, sort_keys=False)
            job["saved_recipe"] = path.name
            self.event(job, "save", f"已保存流程：{name}")
        else:
            raise ValueError("未知操作")
        self.persist(job)
        return {"ok": True}

    async def shutdown(self):
        if hasattr(self,"attention_monitor_future"): self.attention_monitor_future.cancel()
        if getattr(self,'executor_watch',None) is not None: self.executor_watch.cancel()
        tasks = list(self.tasks.values())+list(self.planning.workers.values())+list(self.agent_workspace.workers.values())+list(self.scenario_workspace.workers.values())
        if self.preflight_task and not self.preflight_task.done(): tasks.append(self.preflight_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for key in list(self.sessions):
            session = self.sessions.pop(key, None)
            if session is not None:
                try:await session.close()
                except Exception as exc:logging.getLogger('cloakup').warning('停服时关闭浏览器会话 %s 出错，继续关闭其余会话：%s',key,exc,exc_info=True)
        if self.client is not None:
            from .harness_runtime import close_harnesses
            await close_harnesses(self.client)
            await self.client.raw.close()

    async def verify_action(self,ident,body):
        from .action_gateway import ActionLedger
        ledger=ActionLedger(self.db);operation=ledger.get(ident)
        if not operation['capability'].startswith('web_'):raise ValueError('平台消息必须通过真实会话回执核验，不能人工绕过')
        if operation['state']!='unknown':raise ValueError('只允许核验结果未知的动作')
        state=body.get('state');evidence=body.get('evidence','')
        if body.get('confirmed') is not True or state not in ('verified','failed') or not isinstance(evidence,str) or not 5<=len(evidence.strip())<=2000:raise ValueError('请在原系统核实后确认结果，并填写核验依据')
        ledger.transition(ident,state,evidence=evidence.strip(),verification='administrator',verified_at=time.time())
        self.db.append(operation['run_id'] or ident,{'type':'administrator_action_verification','operation_id':ident,'state':state,'evidence':evidence.strip(),'at':time.time()})
        return {'ok':True,'state':state}

    async def retry_decision(self,case_id,body):
        case=self.cases.load(case_id);person=self.cases.candidate(case,body.get('candidate_id'))
        if not person.get('decision_hold'):raise ValueError('该候选人没有待恢复的决策')
        person['decision_hold']['retry_at']=0;person['decision_wait_until']=0;person['harness_wait_count']=0
        person.pop('harness_decision',None)
        self.cases.audit(case,'harness_decision_retry',candidate_id=person['id'],reason='管理员请求下轮重新观察和决策；不重发未知消息、不启动暂停任务')
        return {'ok':True}

    async def revert_selector_override(self,name):
        """11-28 第四批 Task 3 修正轮 2：撤销自动换用的页面定位，在事件循环线程上改 OVERRIDES 与页面脚本（执行器也在这个线程上读它们）。"""
        from .boss_selectors import revert
        return revert(self.db,name)

    async def update_attention(self,ident,body):
        return self.attention.update(ident,body)

    async def request_resume_archive(self,case_id,body):
        case=self.cases.load(case_id);person=self.cases.candidate(case,body.get('candidate_id'))
        if not person.get('conversation') or not person.get('resumes'):raise ValueError('尚无已绑定会话的附件简历')
        for state in person.get('resume_archives',{}).values():
            if state['status'] in ('failed','downloading'):state['status']='queued'
        person['resume_archive_requested']=True
        self.cases.audit(case,'resume_archive_requested',candidate_id=person['id'],reason='用户请求归档已有简历；不发送候选人消息')
        # 冷静期、执行时段上限外或执行器休息时不另起只读同步：请求已记下，执行器下次收件时归档。
        if not busy_on(self,'boss') and not self.boss_run_blocker('boss_autopilot'):
            await self.create({'mode':'boss_autopilot','params':{'case_id':case_id,'read_only':True,'continuous':False,'new_contacts':False}})
        return {'ok':True,'status':'queued'}

    def followup_policy(self):
        from .followup import DEFAULTS
        try:return self.db.get('followup_policy','default')
        except FileNotFoundError:return {'id':'default','revision':0,'policy':dict(DEFAULTS)}

    async def configure_followup_policy(self,body):
        raise ValueError('追聊策略已迁移到各任务，请在任务配置中修改，不再统一覆盖所有岗位')

    async def configure_case(self, case_id, body):
        return save_config(self.cases,self.cases.load(case_id),body)

    async def autonomy(self, case_id, body):
        case = self.cases.load(case_id)
        enabled = body.get('enabled')
        self.cases.set_autonomy(case, enabled, source='用户在本机工作台设置岗位自动沟通')
        return {'ok':True, 'enabled':enabled}

    def close(self):
        # 只关一次：重复调用（例如停止信号来了两次）直接返回。
        with self._close_lock:
            if self._closing:return
            self._closing = True
        try:
            if self.loop_alive():self.call(self.shutdown())
        finally:
            if not self.loop.is_closed():self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=3)


class LoopStopped(RuntimeError):
    """工作台事件循环线程已经不在了（12-11 issue #3）。"""


LOOP_WATCH_SECONDS = 5
LOOP_DIED_EXIT = 75


def watch_loop(manager, stop, interval=LOOP_WATCH_SECONDS):
    """事件循环线程意外退出时调用一次 stop()（停掉 HTTP 服务，进程退出后由启动器重启）；正常关闭时安静退出。"""
    def run():
        while True:
            if manager._closing:return
            if not manager.loop_alive():
                if not manager._closing:stop()
                return
            time.sleep(interval)
    thread = threading.Thread(target=run, name="workbench-loop-watch", daemon=True);thread.start()
    return thread


def make_server(manager: Workbench, port: int = 8765):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            logging.getLogger("cloakup.web").debug(fmt, *args)

        def send(self, data, status=200, kind="application/json; charset=utf-8", headers=None):
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (headers or {}).items():self.send_header(name, value)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)

        def trusted(self, write=False):
            # Host validation also protects localhost APIs from DNS rebinding.
            ports={str(self.server.server_port),os.environ.get("CLOAKUP_PUBLIC_PORT",str(self.server.server_port))}
            hosts = {f"{h}:{p}" for h in ("127.0.0.1","localhost") for p in ports}
            host = self.headers.get("Host")
            if host not in hosts:
                self.send({"error": "仅允许本机工作台访问"}, 403)
                return False
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{host}":
                self.send({"error": "拒绝跨站请求"}, 403)
                return False
            if write and not secrets.compare_digest(self.headers.get("X-Cloakup-Token", ""), manager.token):
                self.send({"error": "页面会话已过期，请刷新"}, 403)
                return False
            return True

        def browser_view(self, path):
            """12-02 管理员：执行浏览器画面和工作台一个端口，用链接区分（/browser/<平台>/…，browser_view）。返回 True 表示已处理。"""
            from . import browser_view as BV
            found = BV.route(path)
            if found is None:
                if path.startswith('/browser/'):self.send({"error": "没有这个执行浏览器"}, 404);return True
                return False
            platform, rel = found
            if rel == BV.SOCKET_PATH:
                BV.bridge(self, BV.vnc_port(platform));return True
            hit = BV.static_file(platform, rel)
            if hit is None:
                self.send({"error": "没有这个文件"}, 404);return True
            body, kind = hit
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", BV.VIEW_CSP)
            self.end_headers()
            self.wfile.write(body)
            return True

        def do_GET(self):
            if not self.trusted():
                return
            path = self.path.split("?", 1)[0]
            if self.browser_view(path):
                return
            try:
                if path == '/api/health':
                    from .task_notifications import channel as notification_channel
                    alive = manager.loop_alive()
                    self.send({'status':'ok' if alive else 'degraded','loop_thread_alive':alive,'database':manager.db.probe(),'notifications':notification_channel(manager.db)}, 200 if alive else 503)
                elif re.fullmatch(r'/api/agent-tests/[a-f0-9]{32}(?:/export)?',path):
                    self.send(manager.agent_workspace.get_test(path.split('/')[3]))
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/agent-workspace',path):
                    ident=path.split('/')[3]
                    async def workspace_state():
                        release=manager.agent_workspace.bootstrap(ident)
                        return {'release':release,'version':manager.db.get('agent_bundle',release['version_id']),
                                'versions':[v for v in manager.db.list('agent_bundle') if v['task_id']==ident],
                                'catalog':manager.agent_workspace.catalog()}
                    self.send(manager.call(workspace_state()))
                elif re.fullmatch(r'/api/runs/[a-f0-9]{32}/diagnostics',path):
                    self.send(manager.call(manager.diagnostics(path.split('/')[3])))
                elif re.fullmatch(r'/api/readiness/[a-f0-9]{32}',path):
                    report=manager.db.get('readiness',path.split('/')[3])
                    report.pop('signature',None)
                    self.send(report)
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/history',path):
                    self.send(manager.db.history('task',path.split('/')[3]))
                elif path=='/api/boss/jobs':
                    # 岗位选择器：最近一次从 BOSS 读到的岗位（只在本机）与绑定标注；task_id 用于标注“已在本任务／由其他任务管理”。
                    from urllib.parse import parse_qs as _qs
                    from .browser_errands import view as errand_view
                    task_id=(_qs(self.path.split('?',1)[1]).get('task_id') or [None])[0] if '?' in self.path else None
                    if task_id is not None and not re.fullmatch(r'[a-f0-9]{32}',task_id):task_id=None
                    # 11-29 猎聘第 2 批 Task 8：platform 选看哪个平台读到的职位（默认 BOSS）；未登记的平台按 BOSS。
                    from .sourcing_platform import has_adapter
                    view_platform=(_qs(self.path.split('?',1)[1]).get('platform') or ['boss'])[0] if '?' in self.path else 'boss'
                    if not has_adapter(view_platform):view_platform='boss'
                    async def boss_jobs_view():return errand_view(manager,task_id,view_platform)
                    self.send(manager.call(boss_jobs_view()))
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/jobs/changes',path):
                    from .job_changes import changes as job_changes
                    async def job_change_list():return job_changes(manager,path.split('/')[3])
                    self.send(manager.call(job_change_list()))
                elif re.fullmatch(r'/api/runs/[a-f0-9]{32}/trace',path):
                    self.send({'run':manager.db.get('run',path.split('/')[3]),'events':manager.db.trace(path.split('/')[3])})
                elif re.fullmatch(r'/api/resume-files/[a-f0-9]{32}(?:/preview)?',path):
                    from .resume_archive import read_file,word_preview
                    record,data=read_file(manager.cases,path.split('/')[3])
                    if path.endswith('/preview') and record['extension']=='docx':self.send(word_preview(data),kind='text/html; charset=utf-8')
                    else:self.send(data,kind=record['mime'])
                elif path == '/api/daily-reports':
                    from .daily_report import listing
                    self.send({'reports':listing(manager.db)})
                elif re.fullmatch(r'/api/daily-reports/\d{4}-\d{2}-\d{2}(?:\.md)?',path):
                    from .daily_report import KIND
                    ident=path.rsplit('/',1)[1]
                    report=manager.db.get(KIND,ident.removesuffix('.md'))
                    if ident.endswith('.md'):self.send(report['markdown'].encode(),kind='text/markdown; charset=utf-8')
                    else:self.send(report)
                elif path == '/api/platform-reports':
                    # 12-07 管理员：平台日报（按平台）列表与发送设置。
                    from .platform_report import listing as pr_listing, settings as pr_settings
                    self.send({'reports':pr_listing(manager.db),'settings':pr_settings(manager.db)})
                elif path == '/api/ops-report':
                    from .ops_report import overview
                    self.send(overview(manager.db))
                elif re.fullmatch(r'/api/platform-reports/\d{4}-\d{2}-\d{2}-(boss|liepin)\.(md|html)',path):
                    from .platform_report import KIND as PR_KIND
                    name=path.rsplit('/',1)[1];stem,ext=name.rsplit('.',1);report=manager.db.get(PR_KIND,stem[:10]+':'+stem[11:])
                    self.send(report['markdown' if ext=='md' else 'html'].encode(),kind='text/markdown; charset=utf-8' if ext=='md' else 'text/html; charset=utf-8')
                elif path == "/api/state":
                    # 12-11：页面带着手上那份的标识来问；还是那一份就回 304、不再传约 10MB。序列化结果跟着这份快照存一次。
                    entry=manager.call(manager.snapshot_entry(fresh='fresh=1' in self.path.partition('?')[2].split('&')))
                    if self.headers.get('If-None-Match')==entry['etag']:
                        self.send_response(304);self.send_header('ETag',entry['etag']);self.send_header('Cache-Control','no-store');self.end_headers()
                    else:
                        body=entry.get('body')
                        if body is None:body=entry['body']=json.dumps(entry['state'],ensure_ascii=False).encode()
                        self.send(body,headers={'ETag':entry['etag']})
                elif re.fullmatch(r'/api/account-envs/[A-Za-z0-9_%:.-]+/handover',path):
                    # 12-12 账号交接：确认框的拒绝原因与数字（只读）。
                    async def handover_preview():return manager.account_handover_preview(path.split('/')[3])
                    try:self.send(manager.call(handover_preview()))
                    except ValueError as exc:self.send({"error": str(exc)}, 400)
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/rehearsals", path):
                    # 11-30 猎聘外联演练 Task 7：岗位页“首聊演练”区按需取最近 10 批（状态快照不另带）。
                    from .browser_errands import rehearsal_view
                    async def rehearsals():return rehearsal_view(manager,path.split('/')[3])
                    self.send(manager.call(rehearsals()))
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/audit", path):
                    case = manager.cases.load(path.split('/')[3])
                    from urllib.parse import parse_qs as _qs
                    cand=(_qs(self.path.split('?',1)[1]).get('candidate_id') or [None])[0] if '?' in self.path else None
                    if cand is not None:
                        # 11-30：状态里只带最近的审计；候选人的“执行依据”按候选人取完整记录。
                        self.send({'case_id':case['id'],'candidate_id':cand,'audit':__import__('cloakup.case_audit',fromlist=['x']).entries(case,manager.db,candidate_id=cand)});return
                    self.send({'case_id':case['id'],'job':case['job'],
                               'audit':__import__('cloakup.case_audit',fromlist=['x']).entries(case,manager.db),'candidates':case['candidates'],
                               'config_revision':case.get('config_revision',0),'config_history':case.get('config_history',[]),
                               'effective_config':view_config(case),'source_job_snapshot':case.get('source_job_snapshot')})
                elif re.fullmatch(r"/api/tasks/[a-f0-9]{32}/browser-diagnostics", path):
                    from .browser_diagnostics import inspect
                    self.send(manager.call(inspect(manager,path.split('/')[3])))
                elif re.fullmatch(r'/api/runs/[a-f0-9]{32}/incident-screenshots/[a-f0-9]{32}',path):
                    run_id, screenshot_id = path.split('/')[3::2]
                    run = manager.db.get('run',run_id)
                    if not any(r.get('screenshot_id')==screenshot_id for r in run.get('selection_recovery',{}).values()):
                        raise FileNotFoundError()
                    self.send((manager.data / run_id / f'incident-{screenshot_id}.jpg').read_bytes(),kind='image/jpeg')
                elif re.fullmatch(r'/api/attention/[a-f0-9]{32}/scene',path):
                    from .todo_scene import read as read_scene  # 12-22 issue #41：待办现场截图，只在本机工作台给看
                    self.send(read_scene(manager.root,manager.db.get('attention',path.split('/')[3])),kind='image/jpeg')
                elif re.fullmatch(r"/api/runs/[a-f0-9]{32}/screenshot", path):
                    p = manager.data / path.split("/")[3] / "latest.jpg"
                    self.send(p.read_bytes(), kind="image/jpeg")
                elif re.fullmatch(r"/api/runs/[a-f0-9]{32}/csv", path):
                    jid = path.split("/")[3]
                    snapshot = manager.call(manager.snapshot())
                    job = next((r for r in snapshot["runs"] if r["id"] == jid), None)
                    if not job or not job.get("result"):
                        raise FileNotFoundError()
                    data = job["result"].get("result") or {}
                    rows = data.get("books", []) if isinstance(data, dict) else []
                    out = io.StringIO()
                    writer = csv.writer(out)
                    writer.writerow(["书名", "价格", "库存"])
                    for b in rows:
                        # Prevent spreadsheet formula injection from scraped text.
                        writer.writerow([("'" + str(v)) if str(v).startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else v
                                         for v in (b.get("title"), b.get("price"), b.get("in_stock"))])
                    self.send(out.getvalue().encode("utf-8-sig"), kind="text/csv; charset=utf-8")
                elif path in ("/", "/app.js", "/sourcing.js", "/platform.js", "/agents.js", "/style.css"):
                    filename = {"/": "index.html", "/app.js": "app.js", "/sourcing.js": "sourcing.js", "/platform.js":"platform.js", "/agents.js":"agents.js", "/style.css": "style.css"}[path]
                    mime = {"/": "text/html", "/app.js": "text/javascript", "/sourcing.js": "text/javascript", "/platform.js":"text/javascript", "/agents.js":"text/javascript", "/style.css": "text/css"}[path]
                    self.send((ASSETS / filename).read_bytes(), kind=mime + "; charset=utf-8")
                else:
                    self.send({"error": "未找到资源"}, 404)
            except FileNotFoundError:
                self.send({"error": "未找到资源"}, 404)
            except LoopStopped as exc:
                self.send({"error": str(exc)}, 503)
            except Exception:
                logging.getLogger("cloakup.web").exception("读取工作台失败")
                self.send({"error": "读取失败，请查看启动终端"}, 500)

        def do_POST(self):
            if not self.trusted(write=True):
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > (262144 if '/agent-workspace/' in self.path or '/scenarios' in self.path else 32768):
                    raise ValueError("请求大小不合法")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求需要为对象")
                if re.fullmatch(r'/api/daily-reports/\d{4}-\d{2}-\d{2}',self.path):
                    # 手动生成或重算某一天（含当天截至目前）的日报；只读本地记录。
                    from datetime import date
                    from .daily_report import generate
                    day=date.fromisoformat(self.path.rsplit('/',1)[1])
                    self.send(generate(manager,day))
                    return
                held=re.fullmatch(r'/api/cases/([a-f0-9]{32})/(resume-archive|decision-retry|config|must-haves|autonomy|rebind)',self.path)
                if held and manager.case_write_blocker(held.group(1)):raise ValueError(manager.case_write_blocker(held.group(1)))  # 12-12 账号交接写库期间
                if re.fullmatch(r'/api/tasks/[a-f0-9]{32}/greetings/[a-f0-9]{32}/recheck',self.path):
                    tid,cid=self.path.split('/')[3],self.path.split('/')[5]
                    if cid not in manager.definitions.get(tid)['config']['case_ids']:raise ValueError('岗位不属于当前任务')
                    from .greeting_policy import key
                    record=manager.db.get('greeting_readiness',key(tid,cid))
                    record['next_check_at']=0;manager.db.put('greeting_readiness',record['id'],record)
                    result={'status':'queued','detail':'将在本任务下一允许周期只读复核，不立即发送消息或重复保存'}
                elif self.path=='/api/scenarios':
                    result=manager.scenario_workspace.create(body)
                elif re.fullmatch(r'/api/scenarios/[a-f0-9]{32}/(save|context|session|chat|apply|apply_all|merge_preview|merge)',self.path):
                    ident=self.path.split('/')[3];action=self.path.split('/')[-1]
                    async def scenario_action():
                        lab=manager.scenario_workspace
                        if action=='chat':return await lab.chat(ident,body)
                        return {'save':lab.save,'context':lab.test_context,'session':lab.session,'apply':lab.apply,'apply_all':lab.apply_all,'merge':lab.merge,
                                'merge_preview':lambda i,b:lab.merge_preview(i,b.get('target_id'))}[action](ident,body)
                    result=manager.call(scenario_action(),timeout=180)
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/agent-workspace/todo-answer',self.path):
                    from .faq_answers import submit as submit_faq_answer
                    async def faq_answer_action():return submit_faq_answer(manager,self.path.split('/')[3],body)
                    result=manager.call(faq_answer_action())
                elif self.path=='/api/boss/jobs/refresh':
                    from .browser_errands import request_refresh
                    result=manager.call(request_refresh(manager,body))
                elif self.path=='/api/platform-cases':
                    # 11-30：岗位页按平台来源新增岗位（不要求先有任务）。
                    async def new_platform_case_action():return manager.create_platform_case(None,body)
                    result=manager.call(new_platform_case_action())
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/platform-cases',self.path):
                    async def platform_case_action():return manager.create_platform_case(self.path.split('/')[3],body)
                    result=manager.call(platform_case_action())
                elif self.path in ('/api/ops-report/settings','/api/ops-report/test'):
                    from . import ops_report
                    if self.path.endswith('/test'):result=ops_report.test_upload(manager)
                    else:ops_report.save_settings(manager.db,body if isinstance(body,dict) else {});result=ops_report.overview(manager.db)
                elif self.path=='/api/platform-reports/settings':
                    from .platform_report import save_settings
                    result=save_settings(manager.db,body if isinstance(body,dict) else {})
                elif re.fullmatch(r'/api/platform-reports/\d{4}-\d{2}-\d{2}/(boss|liepin)/(generate|send)',self.path):
                    # 管理员手动：重新生成这一份，或（重新）发送这一份（不看自动发送开关，收件人取设置）。
                    from datetime import date as _date
                    from .platform_report import deliver, generate as pr_generate, settings as pr_settings
                    _,_,_,day,platform,verb=self.path.split('/')
                    report=pr_generate(manager,_date.fromisoformat(day),platform)
                    if verb=='send':
                        if not pr_settings(manager.db)['recipient']:raise ValueError('请先设置收件邮箱')
                        report['delivery']=None;manager.db.put('platform_report',report['id'],report)
                        result={'delivery':deliver(manager,report)}
                    else:result={'id':report['id'],'level':report['behaviour']['level']}
                elif self.path=='/api/platform-probe':
                    # 11-30 猎聘外联演练 Task 1：只读采集管理员手动打开的猎聘页面结构；任务或执行器在运行、浏览器没开时 409。
                    from .liepin_probe import ProbeUnavailable, blocker, probe
                    reason=blocker(manager)
                    if reason:
                        self.send({'error':reason},409);return
                    try:result=manager.call(probe(manager),timeout=120)
                    except ProbeUnavailable as exc:
                        self.send({'error':str(exc)},409);return
                elif self.path=='/api/boss/jobs/bind':
                    from .browser_errands import request_bind
                    result={'errands':manager.call(request_bind(manager,body))}
                elif re.fullmatch(r'/api/platform-cases/[a-f0-9]{32}/rehearsal',self.path):
                    # 11-30 猎聘外联演练 Task 6：岗位页“演练一批”：排一条首聊演练代办，只由该平台运行中的执行器在安全点做。
                    from .browser_errands import request_rehearsal
                    result={'errand':manager.call(request_rehearsal(manager,{**body,'case_id':self.path.split('/')[3]}))}
                elif self.path=='/api/platform-search-options':
                    # 12-23：读回猎聘找人页的条件选项，排一条只读维护代办。
                    from .browser_errands import request_search_options
                    result={'errand':manager.call(request_search_options(manager,body))}
                elif self.path=='/api/boss/jobs/jd':
                    # 11-30 猎聘外联演练 Task 3：已绑定职位的猎聘岗位补读职位详情（JD），排一条只读代办。
                    from .browser_errands import request_jd_read
                    result={'errand':manager.call(request_jd_read(manager,body))}
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/jobs',self.path):
                    from .job_changes import request as request_job_change
                    async def job_change_action():return request_job_change(manager,self.path.split('/')[3],body)
                    result=manager.call(job_change_action())
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/must-haves/split',self.path):
                    # 客户反馈拆成必须项草案，只预览不保存；保存走上面的岗位变更（action=must_haves）。
                    from . import screening
                    cid=body.get('case_id')
                    if cid not in manager.definitions.get(self.path.split('/')[3])['config']['case_ids']:raise ValueError('岗位不属于当前任务')
                    existing=(manager.cases.load(cid).get('job_sourcing') or {}).get('must_haves') or []
                    async def split_action():
                        try:return {'items':await screening.split_feedback(manager,body.get('text'),existing)}
                        except screening.ScreeningUnavailable as exc:raise ValueError(str(exc)) from exc
                    result=manager.call(split_action(),timeout=120)
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/agent-workspace/(draft|session|chat|test|publish|todo)',self.path):
                    ident=self.path.split('/')[3];action=self.path.split('/')[-1]
                    async def workspace_action():
                        lab=manager.agent_workspace
                        if action=='draft':return lab.draft(ident,body)
                        if action=='session':return lab.session(ident,body)
                        if action=='chat':return await lab.chat(ident,body.get('session_id'),body)
                        if action=='todo':return await lab.todo_draft(ident,body)
                        if action=='test':return lab.start_test(ident,body)
                        if action=='publish':return lab.publish(ident,body)
                    result=manager.call(workspace_action(),timeout=180)
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/browser-diagnostics',self.path):
                    from .browser_diagnostics import verify_target,greeting_settings,job_pages
                    if body not in ({'action':'verify_existing_target'},{'action':'read_greeting_settings'},{'action':'read_job_pages'}):raise ValueError('不支持的诊断操作')
                    fn={'read_greeting_settings':greeting_settings,'read_job_pages':job_pages}.get(body['action'],verify_target)
                    result=manager.call(fn(manager,self.path.split('/')[3]),timeout=240 if body['action']=='read_job_pages' else 120)
                elif self.path=='/api/browser-capacity':
                    if body.get('action')=='refresh':result=manager.call(manager.refresh_capacity())
                    elif body.get('action')=='release':result=manager.call(manager.release_browser_seat())
                    else:raise ValueError('席位操作不合法')
                elif re.fullmatch(r'/api/account-tasks/[a-f0-9]{32}',self.path):
                    result=manager.call(manager.account_task_action(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/planning-message',self.path):
                    result=manager.call(manager.planning.submit(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/planning-requests/[a-f0-9]{32}/retry',self.path):
                    result=manager.call(manager.planning.retry(self.path.split('/')[3]))
                elif re.fullmatch(r'/api/attention/[a-f0-9]{32}/answer',self.path):
                    todo=manager.db.get('attention',self.path.split('/')[3])
                    result=manager.call(manager.planning.submit(body.get('task_id'),body,todo))
                elif re.fullmatch(r'/api/account-envs/[A-Za-z0-9_%:.-]+/handover',self.path):
                    # 12-12 账号交接：body {'confirm': true, 'abandon_resumes': bool}；建记录后立即返回，后面的步骤在后台做。
                    result=manager.call(manager.start_account_handover(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/account-envs/[A-Za-z0-9_%:.-]+/handover/rollback',self.path):
                    result=manager.call(manager.rollback_account_handover(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/outreach-level/[a-z_]+',self.path):
                    # 12-02 猎聘第 3b 批 Task 7：管理员调低或锁定首聊级别（不能调高）。
                    result=manager.call(manager.set_outreach_level(self.path.split('/')[3],body))
                elif self.path=='/api/first-contact-greetings/liepin':result=manager.call(manager.set_common_greetings(body))
                elif re.fullmatch(r'/api/selector-overrides/[a-z_]+\.[a-z_]+/revert',self.path):
                    # 11-28 第四批 Task 3 修正轮 1：撤销一项自动换用的页面定位（删除替换记录，本进程立即恢复原写法）。
                    from .boss_selectors import REGISTRY
                    name=self.path.split('/')[3]
                    if name not in REGISTRY:raise ValueError('没有这个页面定位')
                    result=manager.call(manager.revert_selector_override(name))
                elif re.fullmatch(r'/api/attention/[a-f0-9]{32}',self.path):
                    result=manager.call(manager.update_attention(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/cases/[a-f0-9]{32}/resume-archive',self.path):
                    result=manager.call(manager.request_resume_archive(self.path.split('/')[3],body))
                elif self.path == '/api/followup-policy':
                    result=manager.call(manager.configure_followup_policy(body))
                elif self.path == '/api/preflight':
                    result=manager.call(manager.test_environment(body))
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}/plan',self.path):
                    result=manager.call(manager.generate_definition_plan(self.path.split('/')[3]),timeout=160)
                elif self.path == '/api/tasks':
                    result=manager.call(manager.save_definition(body))
                elif re.fullmatch(r'/api/tasks/[a-f0-9]{32}',self.path):
                    result=manager.call(manager.save_definition(body,self.path.split('/')[3]))
                elif self.path == "/api/runs":
                    result = manager.call(manager.create(body))
                elif re.fullmatch(r'/api/actions/[a-f0-9]{64}/verify',self.path):
                    result=manager.call(manager.verify_action(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/cases/[a-f0-9]{32}/decision-retry',self.path):
                    result=manager.call(manager.retry_decision(self.path.split('/')[3],body))
                elif re.fullmatch(r'/api/cases/[a-f0-9]{32}/answer-preview',self.path):
                    from .answering import answer_question
                    question=body.get('question')
                    if not isinstance(question,str) or not 1<=len(question.strip())<=1000:raise ValueError('请输入1至1000字的问题')
                    result=answer_question(manager.cases.load(self.path.split('/')[3]),question)
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/config", self.path):
                    result = manager.call(manager.configure_case(self.path.split('/')[3],body))
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/must-haves", self.path):
                    # 12-07：还没纳入验证后发布任务的岗位，在岗位页直接保存必须项（加入任务时随快照一起验收）。
                    from .job_config import save_must_haves
                    result=save_must_haves(manager.cases,manager.cases.load(self.path.split('/')[3]),body)
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/rebind", self.path):
                    result = manager.rebind_boss_job(self.path.split('/')[3], body)  # 12-12 账号交接后 BOSS 岗位重新绑定职位（交接写库期间由上面的 case_write_blocker 拦）
                elif re.fullmatch(r"/api/cases/[a-f0-9]{32}/autonomy", self.path):
                    result = manager.call(manager.autonomy(self.path.split('/')[3],body))
                elif re.fullmatch(r"/api/runs/[a-f0-9]{32}/action", self.path):
                    result = manager.call(manager.action(self.path.split("/")[3], body))
                else:
                    self.send({"error": "未找到接口"}, 404)
                    return
                self.send(result)
            except LoopStopped as exc:
                self.send({"error": str(exc)}, 503)
            except (ValueError, RecipeError, FileNotFoundError, FileExistsError, KeyError) as exc:
                self.send({"error": str(exc)}, 400)
            except Exception:
                logging.getLogger("cloakup.web").exception("工作台操作失败")
                self.send({"error": "操作失败，请查看启动终端"}, 500)

    return ThreadingHTTPServer((os.environ.get("CLOAKUP_BIND_HOST","127.0.0.1"), port), Handler)


def ensure_consent(db, *, now=None):
    """12-11 管理员（issue #2）：新机器的库里没有脱敏招聘对话授权、工作台里也没有地方开，隔离验收直接被拒。
    启动时库里没有就写入（目的地只能是代码里已批准的 APPROVED_HOST）；已有记录（包括被关掉的）一律不动。写入返回 True。
    放在这里而不是 conversation_semantics.py：那个文件含话术，改动会让代码更新后的自动发布停下。"""
    from .conversation_semantics import CONSENT_ID, APPROVED_HOST
    try:
        db.get('disclosure_consent', CONSENT_ID); return False
    except FileNotFoundError: pass
    db.put('disclosure_consent', CONSENT_ID, {'enabled': True, 'mode': 'anonymous_conversation', 'host': APPROVED_HOST,
                                               'granted_by': 'system_bootstrap', 'granted_at': time.time() if now is None else now})
    from .logbook import log
    log('state', type='disclosure_consent', actor='system', reason='bootstrap_missing', id=CONSENT_ID, host=APPROVED_HOST)
    return True


def ensure_resume_scoring_consent(db, *, now=None):
    """12-19 管理员（issue #32，照 #2）：新机器的库里没有简历脱敏评分授权、工作台里也没有地方开，推荐评分一直“未生成”。
    启动时库里没有就写入（目的地只能是代码里已批准的 APPROVED_HOST）；已有记录（包括被关掉的）一律不动。写入返回 True。"""
    from .resume_scoring import CONSENT_ID, CONSENT_MODE, APPROVED_HOST
    try:
        db.get('disclosure_consent', CONSENT_ID); return False
    except FileNotFoundError: pass
    db.put('disclosure_consent', CONSENT_ID, {'enabled': True, 'mode': CONSENT_MODE, 'host': APPROVED_HOST,
                                               'granted_by': 'system_bootstrap', 'granted_at': time.time() if now is None else now})
    from .logbook import log
    log('state', type='disclosure_consent', actor='system', reason='bootstrap_missing', id=CONSENT_ID, host=APPROVED_HOST)
    return True


def serve(root: Path, port: int = 8765):
    manager = Workbench(root)
    # 12-04 管理员“以仓库为准”：跟随仓库的机器每次启动把方案同步成仓库版本；方案机器只在没有方案时带上默认方案。失败只记日志，不挡启动。
    try:
        from . import scheme_package
        scheme_package.on_start(manager.db)
    except Exception:
        logging.getLogger("cloakup.web").exception("默认方案自动导入失败，可以稍后用 scripts/import_scheme.py 手动导入")
    try:
        ensure_consent(manager.db)
    except Exception:
        logging.getLogger("cloakup.web").exception("脱敏招聘对话授权自动写入失败")
    try:
        ensure_resume_scoring_consent(manager.db)
    except Exception:
        logging.getLogger("cloakup.web").exception("简历脱敏评分授权自动写入失败")
    try:
        server = make_server(manager, port)
    except Exception:
        manager.close()
        raise
    previous_term = previous_break = None
    if threading.current_thread() is threading.main_thread():
        def stop_signal(signum, frame):
            raise KeyboardInterrupt()
        previous_term = signal.signal(signal.SIGTERM, stop_signal)
        # Windows 启动器用 CTRL_BREAK_EVENT 停服务（Python 收到 SIGBREAK），与 SIGTERM 走同一条 manager.close() 路径
        if hasattr(signal, "SIGBREAK"): previous_break = signal.signal(signal.SIGBREAK, stop_signal)
    print(f"\nCloakup 工作台：http://127.0.0.1:{server.server_port}\n按 Ctrl+C 停止服务。", flush=True)
    previous_hook = threading.excepthook
    def thread_hook(args):
        # 后台线程的异常也进日志，不只打到控制台（12-11 issue #3：循环线程没了却找不到痕迹）。
        logging.getLogger("cloakup.web").error("后台线程 %s 异常退出", getattr(args.thread, "name", "?"), exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        previous_hook(args)
    threading.excepthook = thread_hook
    loop_died = []
    watch_loop(manager, lambda: (loop_died.append(True), threading.Thread(target=server.shutdown, daemon=True).start()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        threading.excepthook = previous_hook
        server.server_close()
        manager.close()
        if previous_term is not None: signal.signal(signal.SIGTERM, previous_term)
        if previous_break is not None: signal.signal(signal.SIGBREAK, previous_break)
    if loop_died:
        # 非零退出：Windows 启动器和容器的 supervisord 都会重新拉起工作台。
        raise SystemExit(LOOP_DIED_EXIT)
