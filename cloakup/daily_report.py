"""每日执行报告：出现了哪些异常、能否自动修复，以及操作效率上可以优化的地方。

只读本地记录（运行事件、任务状态历史、岗位审计与候选人消息、待办、飞书通知），
不访问网站、不调用模型、不改任何业务状态。

前一天的报告在次日凌晨由后台监控生成；服务停机错过的日期，下次启动后补生成，
最多回补 BACKFILL_DAYS 天。
"""
from __future__ import annotations

import os
import re
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KIND = 'daily_report'
VERSION = 2
BACKFILL_DAYS = 14
# 次日过了这个时间才生成前一天的报告，让跨零点仍在写入的记录落盘。
READY_AFTER = timedelta(minutes=10)
CHECK_INTERVAL = 600
IDLE_GAP_MINUTES = 30
QUICK_PASS_SECONDS = 15 * 60


def report_timezone():
    return ZoneInfo(os.environ.get('CLOAKUP_REPORT_TZ') or 'Asia/Shanghai')


# 类别 -> (名称, 能否自动修复, 处理方式)。auto：执行器自己处理；partial：多数自动，个别需人；manual：必须人工。
CATEGORIES = {
    'selection': ('会话选择恢复', 'auto', '单条会话失败自动重试，用完次数只放下这一条；只有页面级问题才暂停任务'),
    'isolation': ('隔离会话暂缓新开聊', 'partial', '到期只读复核通过后自动解除；长期复核不过需管理员核对原会话或允许开聊例外'),
    'outreach': ('岗位推荐页暂无可联系的人', 'auto', '当天不再为该岗位首聊，剩余额度按权重让给其他岗位；次日自动恢复'),
    'outreach_screened': ('岗位本批审阅的人不符合必须项或初筛暂不可用', 'auto', '先让其他岗位开聊，约 30 分钟（猎聘约 12 分钟）后再看该岗位；不让出当天额度'),
    'outreach_few': ('猎聘搜索结果太少', 'auto', '条件收得太紧：约 12 分钟后放宽一档再找，不让出当天额度；放宽到最低一档仍没人才让出'),
    'outreach_pacing': ('首聊每小时上限', 'auto', '每小时首聊不超过 当天额度÷当天执行时段小时数×1.5，且最多 2 次（账号每天最多 8 次），两批之间约隔 15 分钟，被拦后约 10–15 分钟再试；到上限等下一个整点，收件和回复照常；额度没用完也不在傍晚加速'),
    'profile_views': ('打开资料到当天上限', 'auto', '该岗位当天不再打开推荐资料，剩余首聊额度让给其他岗位，次日自动恢复；账号每天合计 24 份、每批最多 3 份，按岗位权重分'),
    'screening': ('首聊前初筛暂不可用', 'auto', '只放下这一位约 30 分钟，其他候选人照常；持续失败检查模型网关'),
    'outreach_entry': ('开聊入口暂不可用', 'auto', '推荐页没加载出来时先重开一次；仍不行只暂缓开聊约 15 分钟，收件照常'),
    'page_read': ('沟通页读取超时', 'auto', '按收件间隔重读；单个岗位连续 3 次只放下该岗位约 30 分钟，其他岗位照常；所有岗位都连续 3 次才按页面级问题停止本轮'),
    'profile_changed': ('推荐资料两次打开不一致', 'auto', '放下该候选人、作废未发送草稿，下一批继续'),
    'release_changed': ('发布版本与任务绑定不一致', 'partial', '岗位问答生效时自动换绑；其他发布需暂停并恢复任务'),
    'release': ('部分岗位验收失效', 'manual', '只停失效岗位的发送，其他岗位照常；需在 Agent 工作空间重新验收该岗位'),
    'account_handover_release': ('账号交接后自动验收发布', 'partial', '全部岗位在新账号里重新绑定后，系统自动建草案、跑完整隔离验收并发布，不恢复任务（管理员确认新账号正常后自己点继续）；场景失败先再跑一次，出错约 5 分钟后再试，合计 2 次仍不成功生成待办'),
    'account_rebind': ('账号交接后岗位待重新绑定', 'manual', '只停这些岗位，其他岗位照常；需在新账号里读职位列表并在岗位页重新绑定职位'),
    'license': ('浏览器授权校验失败', 'auto', '有限次随机退避重试；持续失败需检查许可证与网络'),
    'capacity': ('浏览器名额占用', 'auto', '自动等待名额释放；长时间占用需关闭其他环境的浏览器'),
    'greeting': ('首聊话术核验未通过', 'manual', '核对该岗位话术设置；只影响该岗位新开聊'),
    'greeting_unwritten': ('首聊话术未能写入 BOSS', 'auto', '首聊照常，候选人收到 BOSS 上该岗位现有的招呼语；约 10 分钟后再试写入'),
    'login': ('登录失效', 'manual', 'BOSS 看到登录页立即停下、只能管理员恢复：登录 BOSS、查看账号状态后在任务页点继续；恢复后低速运行到次日 24 点。其他平台在执行浏览器重新登录'),
    'verification': ('平台要求验证', 'manual', 'BOSS 要求验证时立即停下、只能管理员恢复，恢复后低速运行到次日 24 点；其他平台在执行浏览器完成验证'),
    'draft': ('发现未发送草稿', 'manual', '检查并处理草稿后继续'),
    'send_aborted': ('点发送前中止', 'auto', '消息一定没发出，记为未发送、删掉自己打的字，下一轮按最新对话重新决定；删不掉时页面检查会暂停任务'),
    'delivery_unknown': ('送达结果未确认', 'manual', '设计上不自动重发；等待回执同步或人工核对'),
    'decision_held': ('模型决策暂缓', 'auto', '退避后重试（约 5 分钟、15 分钟、1 小时、4 小时封顶）；Harness 对未处理来信连续选择等待的同一位候选人连续暂缓满 6 次才生成待办；持续失败检查模型网关'),
    'notification': ('飞书通知未送达', 'partial', '可重试错误自动重试；结果未知不重发，需人工核对'),
    'platform_risk': ('平台风险提示', 'manual', '页面出现“操作过于频繁／环境存在异常／账号存在异常／异常访问行为”等风险提示（含一闪而过的提示）时立即暂停任务交给管理员，不等提示消失、不自动重启；管理员恢复后当天不再首聊，只收件和回复，次日恢复（BOSS 低速运行到次日 24 点，期间不首聊；7 天内再次出现先冷静 3 个自然日）；“外挂／插件工具／第三方工具／违规／封禁／限制使用”属反自动化类警告，恢复后当天和次日都不首聊'),
    'task_error': ('任务异常停止', 'partial', '执行器出错后系统自动重启（约 2、5、15、30 分钟后，连续最多 4 次、每天最多 6 次），重启后先只读核对、不重发消息；到上限或登录、验证、草稿、授权类问题需管理员处理后恢复'),
    'job_change': ('岗位变更生效', 'auto', '加入、撤下、移除岗位与调整权重、总额在执行器安全点生效；加入的岗位须先通过本岗位隔离验收，未生效时生成待办'),
    'outreach_rehearsal': ('首聊演练（只读，停在发送前）', 'auto', '管理员在岗位页登记一批，执行器在安全点做：搜索最多 2 次、打开最多 3 份详情、初筛、Harness 决定后记下，不开聊、不发送；结果在岗位审计里'),
    'browser_errand': ('浏览器代办（读取、绑定 BOSS 岗位）', 'partial', '执行器在执行时段内的安全点一轮做一条，做完回沟通页；单条失败只标记这一条并生成待办，掉登录或平台校验照常停止'),
    'page_health': ('BOSS 页面打不开', 'partial', '页面空白（一直加载中、内容出不来）只刷新 1 次、每天最多 3 次，仍空白就暂停任务，约 2 小时后再看一次，每天最多这样自动恢复 1 次；其他原因打不开的自动刷新、重开标签页、从左侧菜单进入，因此暂停的任务在执行时段内按间隔再试（每次暂停最多 6 次、每天每任务最多自动恢复 3 次），页面确认安全后自动恢复并先只读核验原会话；有草稿、掉登录、验证或发布未验收需管理员处理'),
    'page_advisor': ('页面恢复顾问', 'partial', '固定自愈用尽后，模型只看页面结构（菜单名、弹窗标题与按钮名、区域标签，不含候选人内容），在重载、后退、点已登记菜单、关闭安全弹窗、等待、放弃中选一步，程序核对后执行再复查；每次最多 3 步、每天最多 6 次；用尽或放弃按原规则暂停交给管理员，待办附它的判断与页面结构摘要'),
    'page_problem': ('登录、验证或草稿暂停后自动继续', 'partial', '因输入框有未发送文字（猎聘还包括登录失效、平台验证）暂停的任务，管理员在执行浏览器处理好后，系统在执行时段内约每 10 分钟只读检查一次，页面完全正常就自动继续（第一轮只读）；不替人登录、填验证码或动输入框；每次暂停最多查 36 次、每天 72 次，到上限需管理员点继续；猎聘页面上看不懂的弹窗不在此列：系统停止自动检查，只能管理员查看后点继续'),
    'auto_release': ('代码更新后自动验收发布', 'partial', '只换了执行代码、内容与生效版本一致时，系统自动建草案、跑完整隔离验收、发布并恢复因此暂停的任务（恢复后第一轮只读）；场景失败先再跑一次完整验收；内容有不同、同一份代码试满 2 次（出错或场景失败合计）时交给管理员按原流程处理'),
    'plan_missing': ('任务没有有效计划，首聊暂停', 'manual', '任务配置或岗位资料变化后计划过期：开批前先查，没有有效计划就不搜索、不打开资料，生成待办；重新验收发布或重新规划后自动继续'),
    'job_facts_missing': ('岗位没有脱敏岗位事实，首聊暂停', 'manual', '开批前先查：岗位没有保存脱敏岗位事实就不搜索、不打开资料，机会让给别的岗位，生成待办；管理员核对保存并发布后自动继续'),
    'contact_blocked': ('发出的文字里有联系方式，已拦下未发送', 'manual', '猎聘发给候选人的文字在授权前检查网址、微信号、微博、邮箱、电话号码、QQ 号；命中就不发送、不占发送记录，生成待办（来自事实或常见问题的请管理员改掉，系统生成的稍后重新生成）'),
    'first_contact_admin': ('猎聘首聊交给管理员代点', 'manual', '猎聘首聊人工阶段：系统逐条核对、Harness 决定联系后不点任何按钮，记下“等管理员代点”并生成待办（候选人编号、开聊职位、打招呼语原文、简历标识与详情页地址），每天最多 1 条，之后不再开首聊批次；管理员在猎聘亲手打一次招呼，系统在“我发起的”里对上后转为已发出，7 天没人处理自动作废'),
    'contact_setup': ('猎聘开聊弹窗与岗位记录对不上', 'manual', '开聊弹窗里找不到岗位绑定的职位、没有与岗位首聊话术原文全等且唯一的打招呼语、或选好后复核不一致：不点“立即开聊”、关掉弹窗、释放发送占位，当天放下这个岗位的首聊并生成待办；管理员改岗位记录或改回平台，下一次核对通过后自动关闭'),
    'contact_not_submitted': ('猎聘开聊弹窗里没能完成选择', 'partial', '12-20 issue #42：开聊弹窗里的目标（如“开聊职位”选项）点不到等单条问题，发生在点“立即开聊”之前：没有发出消息，释放发送占位、不记回执不明，这一位冷却约 30 分钟，结束本批，下一批再试；同一原因反复出现时查 liepin_contact 的 job_option_unresolved 日志'),
    'manual_card': ('候选人发来卡片类消息，转人工', 'manual', '猎聘候选人发来附件、平台卡片或交换电话／微信请求时，系统不自动回复、不点卡片上的按钮，生成待办请人工查看并下载归档或由顾问处理；管理员写说明关闭待办后恢复自动处理'),
    'outreach_level': ('首聊额度调整', 'partial', '猎聘、BOSS 每天首聊上限按级别逐步放开（猎聘 5→50、BOSS 8→20，按平台各算各的）：干净的一天（没有风险提示、首聊没有页面级暂停、回执不明不超过 1 条、至少 1 次系统首聊）后升一级，不需要处理；连续两天回执不明超过 1 条退一级并生成待办（已是最低档时不再下调，同样生成待办），请在猎聘“我发起的”（BOSS 为沟通列表）里核对这些招呼是否发出；平台风险提示后退回第 1 级（管理员恢复时；没有在运行的任务时当场），不需要处理；管理员只能调低或锁定'),
    'conversation_origin': ('管理员手动发起的会话不接手', 'auto', '猎聘只接手候选人发起或系统首聊的会话；最早一条是我方发出、本机没有系统发出记录的会话判为管理员手动发起，不回复、不追聊、不索要简历，之后也不再打开，由管理员自己跟进'),
    'executor_rest': ('执行器定时休息', 'auto', '执行器连续运行约 50 分钟后休息 10–20 分钟，休息期间不读取、不点击、不跳转页面，结束后自动继续；重启不会跳过到点的休息'),
    'action_budget': ('页面操作上限', 'auto', '账号每小时、每天的页面操作有上限（BOSS 第 1 级 60／350，12-03 管理员为回复积压提高；猎聘按级别；点击、输入、打开或刷新页面、打开会话、程序滚动列表一段各计 1 次，配置只能调低），其中整页跳转（打开网址、刷新、后退）每小时最多 6 次；本小时用完等下一个整点再继续，不生成待办；当天用完当天不再操作页面、生成待办，次日自动关闭；登录、验证和风险提示检查不受限制'),
    'service_restart': ('服务重启', 'partial', '重启后自动核验环境并恢复原先运行的任务；核验不通过时保持暂停并写明原因'),
}
FIXABILITY = {'auto': '可自动修复', 'partial': '部分可自动修复', 'manual': '需人工处理'}

# (类别, 结果, 匹配)。匹配为事件 kind 或消息片段，按顺序取第一条命中的规则。
EVENT_RULES = [
    ('page_advisor', 'auto_recovered', ('msg', '页面恢复顾问已让')),
    ('page_advisor', 'stopped', ('msg', '页面恢复顾问未能恢复')),
    ('page_problem', 'auto_recovered', ('msg', '系统已自动继续任务')),
    ('page_problem', 'waiting', ('msg', '暂停期间只读检查执行浏览器')),
    ('page_problem', 'stopped', ('msg', '页面问题暂停已停止自动检查')),
    ('page_problem', 'waiting', ('msg', '页面问题暂停期间未自动检查：执行代码已更新')),
    ('page_problem', 'manual', ('msg', '页面问题暂停期间未自动检查')),
    ('page_problem', 'manual', ('msg', '任务未能自动继续')),
    ('selection', 'auto_recovered', ('msg', '会话选择已恢复')),
    ('selection', 'isolated', ('msg', '已先放下')),
    ('selection', 'paused', ('re', r'恢复核验 \d+/\d+')),
    ('page_health', 'auto_recovered', ('msg', '系统已自动恢复任务')),
    ('page_health', 'retry', ('msg', '沟通页仍打不开')),
    ('page_health', 'stopped', ('msg', '空白暂停已停止自动检查')),
    ('page_health', 'paused', ('msg', '仍不正常；任务先停下，没有发送任何消息')),
    ('page_health', 'manual', ('msg', '暂停期间检查沟通页')),
    ('page_health', 'manual', ('msg', '任务未能自动恢复')),
    ('page_health', 'manual', ('msg', '页面恢复后也无法自动恢复任务')),
    ('page_health', 'stopped', ('msg', '沟通页自动恢复已停止自动重试')),
    ('isolation', 'outreach_held', ('msg', '岗位有未核实的隔离会话')),
    ('outreach_entry', 'retry', ('msg', '主动开聊入口暂不可用')),
    ('outreach', 'job_exhausted', ('msg', '额度让给其他岗位')),
    ('outreach_screened', 'job_screened_out', ('msg', '先让其他岗位开聊')),
    # 12-23：猎聘搜索结果太少，稍后放宽再找。
    ('outreach_few', 'job_screened_out', ('msg', '该岗位这次搜索结果太少')),
    ('outreach_pacing', 'waiting', ('msg', '本小时首聊已达上限')),
    # 11-30 猎聘外联演练终审 Minor 12：演练被暂缓、没做完先归到首聊演练，不算“读取、绑定 BOSS 岗位”的浏览器代办。
    ('outreach_rehearsal', 'waiting', ('msg', '浏览器代办暂缓：首聊演练')),
    ('outreach_rehearsal', 'failed', ('msg', '浏览器代办未完成：首聊演练')),
    # 11-28 二批终审：代办被页面预算暂缓的事件里也带“页面操作已达上限”，先归到浏览器代办。
    ('browser_errand', 'waiting', ('msg', '浏览器代办暂缓')),
    ('executor_rest', 'waiting', ('msg', '执行器已连续运行约 50 分钟')),
    ('action_budget', 'waiting', ('msg', '本小时页面操作已达上限')),
    ('action_budget', 'waiting', ('msg', '本小时整页跳转已达上限')),
    ('action_budget', 'waiting', ('msg', 'BOSS 低速期内最近 10 分钟的页面操作已较多')),
    ('action_budget', 'waiting', ('msg', 'BOSS 低速期内本小时往下滚动沟通列表已达上限')),
    ('platform_risk', 'outreach_held', ('msg', 'BOSS 账号异常恢复后的低速期内不首聊')),
    ('action_budget', 'waiting', ('msg', '今天的页面操作已达上限')),
    ('action_budget', 'waiting', ('msg', '页面操作已达上限，本次未点击打招呼')),
    # 11-29 Fix round 2：开始多步页面操作前余量不够（ActionBudgetExhausted 带 need）的说法。
    ('action_budget', 'waiting', ('msg', '剩下的页面操作不够')),
    # 12-03 回复优先（autopilot.INBOX_FIRST_MESSAGE）：收件因预算没读完，本轮不新增开聊；12-10 只读轮之后先收件（INBOX_AFTER_RESTART_MESSAGE）用同一句。
    ('action_budget', 'waiting', ('msg', '先处理来信，本轮不新增开聊')),
    # 12-03 回复优先（autopilot.REPLY_FIRST_MESSAGE）：有来信没回，本轮不新增开聊。
    ('action_budget', 'waiting', ('msg', '还有候选人的来信没回，先回复')),
    ('profile_views', 'job_exhausted', ('msg', '今天打开资料已到上限')),
    ('screening', 'retry', ('msg', '初筛暂不可用')),
    ('page_read', 'job_held', ('msg', '只放下该岗位约 30 分钟')),
    ('page_read', 'stopped', ('msg', '连续 3 次读取超时')),
    ('page_read', 'retry', ('msg', '沟通页面读取暂未完成')),
    ('profile_changed', 'skipped', ('msg', '资料在核对时发生变化')),
    ('account_handover_release', 'waiting', ('msg', '账号交接后系统开始自动验收')),
    ('account_handover_release', 'manual', ('msg', '账号交接后自动验收通过并已发布')),   # 发布了，但任务等管理员确认新账号后恢复
    ('account_handover_release', 'retry', ('msg', '账号交接后自动验收这次')),
    ('account_handover_release', 'manual', ('msg', '账号交接后自动验收未通过')),
    ('auto_release', 'waiting', ('msg', '代码更新后系统开始自动验收')),
    ('auto_release', 'auto_recovered', ('msg', '代码更新后自动验收通过并已发布')),
    ('auto_release', 'retry', ('msg', '代码更新后自动验收这次没有完成')),
    ('auto_release', 'retry', ('msg', '代码更新后自动验收这次有场景没通过')),
    ('auto_release', 'manual', ('msg', '代码更新后自动验收未通过')),
    ('auto_release', 'manual', ('msg', '系统没有自动验收发布')),
    ('release_changed', 'waiting', ('msg', '发布版本已变化')),
    ('release', 'job_not_validated', ('msg', '部分岗位验收已失效')),
    ('account_rebind', 'needs_rebind', ('msg', '账号已交接，部分岗位要在新账号里重新绑定职位')),
    ('license', 'retry', ('msg', '浏览器授权校验暂未通过')),
    ('capacity', 'waiting', ('kind', 'browser_capacity')),
    ('capacity', 'auto_recovered', ('kind', 'browser_ready')),
    ('greeting', 'outreach_held', ('msg', '仅暂停本岗位新增开聊')),
    ('greeting_unwritten', 'retry', ('msg', '首聊话术未能写入 BOSS')),
    ('login', 'manual', ('kind', 'access_required')),  # 12-24 起不再产生（运行里不再原地等登录），留着认当天更新前的事件
    ('login', 'auto_recovered', ('kind', 'access_restored')),
    ('verification', 'manual', ('msg', '平台要求验证')),
    ('draft', 'manual', ('msg', '发现未发送的草稿')),
    ('send_aborted', 'manual', ('msg', '任务会在页面检查时暂停')),
    ('send_aborted', 'auto_recovered', ('msg', '本次未点击发送')),
    ('delivery_unknown', 'manual', ('msg', '本次消息回执未核实')),
    ('job_change', 'applied', ('msg', '岗位变更已在安全点生效')),
    # 12-01 3a 设计 5.3：管理员手动发起的会话不接手（autopilot.ADMIN_MANUAL_SKIPPED），只计入日报。
    ('conversation_origin', 'admin_manual', ('msg', '管理员手动发起的会话不接手')),
    # 12-01 3a 设计 5.7：候选人发来卡片类消息转人工（autopilot.CARD_MANUAL_REVIEW）。
    ('manual_card', 'manual', ('msg', '候选人发来卡片类消息')),
    # 12-22 issue #75：任务没有有效计划（autopilot.PLAN_MISSING_MESSAGE）。
    ('plan_missing', 'manual', ('msg', '没有有效的任务计划，首聊暂停')),
    # 12-27：岗位没有脱敏岗位事实（autopilot.FACTS_MISSING）。
    ('job_facts_missing', 'manual', ('msg', '没有可用的脱敏岗位事实，首聊暂停')),
    # 12-01 3a 设计 5.5：发出文字含联系方式被拦下（autopilot.CONTACT_BLOCKED）。
    ('contact_blocked', 'manual', ('msg', '发给候选人的文字里有联系方式，本条未发送')),
    # 12-02 猎聘第 3b 批 Task 5：猎聘首聊（autopilot.GREETING_CONTACT、FIRST_CONTACT_HANDED、CONTACT_SETUP_MISMATCH）。
    ('contact_blocked', 'manual', ('msg', '首聊招呼语里有联系方式')),
    ('first_contact_admin', 'manual', ('msg', '猎聘首聊交给管理员代点')),
    # 12-02 猎聘第 3b 批 Task 6：首聊记录在“我发起的”会话里对上（autopilot.FIRST_CONTACT_MATCHED）。
    ('first_contact_admin', 'matched', ('msg', '猎聘首聊已在“我发起的”里对上')),
    ('contact_setup', 'manual', ('msg', '猎聘开聊弹窗与岗位记录对不上')),
    ('contact_not_submitted', 'retry', ('msg', '开聊弹窗里没能完成选择')),
    # 12-02 猎聘第 3b 批 Task 7：首聊级别升降（autopilot.evaluate_outreach_level、OUTREACH_LEVEL_REASONS）；降级的先于升级归类。
    # 修正轮 1：降级事件以“已生成待办，请核对”结尾（OUTREACH_LEVEL_ENDINGS），升级仍是“不需要处理”。
    # 修正轮 2：已在第 1 级时额度不再下调（autopilot.OUTREACH_LEVEL_FLOOR），同样生成待办。
    # 12-02 终审：平台风险提示让级别退回第 1 级（workbench.LEVEL_RESET_EVENT），不需要处理。
    ('outreach_level', 'reset', ('msg', '首聊额度因平台风险提示退回每天')),
    ('outreach_level', 'kept_lowest', ('msg', '额度已是最低档')),
    ('outreach_level', 'lowered', ('msg', '个（连续两天首聊回执不明')),
    ('outreach_level', 'raised', ('msg', '首聊额度从每天')),
    # 11-30 猎聘外联演练 Task 6：演练开始一句、结束一句（结束句随浏览器代办完成写出），先于浏览器代办归类。
    ('outreach_rehearsal', 'started', ('msg', '开始首聊演练')),
    ('outreach_rehearsal', 'done', ('msg', '演练完成：')),
    ('browser_errand', 'done', ('msg', '浏览器代办已完成')),
    ('browser_errand', 'failed', ('msg', '浏览器代办未完成')),
    # 11-30 猎聘外联演练 Task 4：读到 JD 后生成必须项草稿，等管理员核对保存并发起规划（browser_errands.DRAFTS_READY）。
    ('browser_errand', 'manual', ('msg', '条必须项草稿，请在岗位页核对后保存')),
    # 11-29 Fix round 2：排队的运行轮到时被账号级闸拦下（workbench._execute）。
    ('platform_risk', 'waiting', ('msg', '这次运行没有开始：没有在 BOSS 上执行：平台反自动化类警告后的冷静期')),
    ('platform_risk', 'waiting', ('msg', '这次运行没有开始：没有在 BOSS 上执行：BOSS 账号 7 天内第二次出现账号异常')),
    ('executor_rest', 'waiting', ('msg', '这次运行没有开始：没有在 BOSS 上执行：执行器休息中')),
    # 11-29 猎聘第 2 批 Task 9：猎聘的同类事件（workbench 按平台显示名写）。
    ('platform_risk', 'waiting', ('msg', '这次运行没有开始：没有在 猎聘 上执行：平台反自动化类警告后的冷静期')),
    ('executor_rest', 'waiting', ('msg', '这次运行没有开始：没有在 猎聘 上执行：执行器休息中')),
    ('platform_risk', 'manual', ('msg', '当时没有在运行的任务')),
    ('platform_risk', 'stopped', ('msg', '平台出现风险提示')),
    # 12-24 issue #86：BOSS 登录失效、要求验证按账号异常停下，管理员恢复后低速到次日 24 点。
    ('platform_risk', 'stopped', ('msg', 'BOSS 账号异常：')),
    ('platform_risk', 'auto_recovered', ('msg', 'BOSS 账号恢复后第一轮只读核对正常')),
    ('platform_risk', 'outreach_held', ('msg', '管理员已在 BOSS 账号异常后恢复任务')),
    ('platform_risk', 'outreach_held', ('msg', '平台风险提示后恢复任务：今天不再首聊')),
    ('platform_risk', 'outreach_held', ('msg', '平台风险提示后恢复任务：这是反自动化类警告')),
    # 12-03 管理员破例（autopilot.RISK_HOLD_WAIVED_MESSAGE）：反自动化类警告后的第二个不首聊日提前结束。
    ('platform_risk', 'hold_waived', ('msg', '管理员对今天破例：反自动化类警告后')),
    ('task_error', 'auto_recovered', ('msg', '系统已自动重启执行器')),
    ('task_error', 'retry', ('msg', '后自动重启执行器')),
    ('task_error', 'stopped', ('msg', '已停止自动重启')),
    ('task_error', 'stopped', ('kind', 'error')),
]


def _classify(event):
    message = str(event.get('message', ''))
    for category, outcome, (how, value) in EVENT_RULES:
        if how == 'kind' and event.get('kind') == value:
            return category, outcome
        if how == 'msg' and value in message:
            return category, outcome
        if how == 're' and re.search(value, message):
            # “恢复核验 n/3”：带“已暂停任务／任务已暂停”是暂停，否则是重试中。
            return category, 'paused' if ('已暂停任务' in message or '任务已暂停' in message) else 'retry'
    return None


def day_bounds(day: date, tz=None):
    tz = tz or report_timezone()
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _clock(ts, tz):
    return datetime.fromtimestamp(ts, tz).strftime('%H:%M')


def _minutes(seconds):
    return round(seconds / 60)


def _window_minutes(db, day, tz):
    """当天计划执行时段（分钟），取运行中的任务配置；没有配置时按全天不限。"""
    from .task_policy import DEFAULT_SCHEDULE
    schedules = []
    for task in db.list('task'):
        schedule = task.get('config', {}).get('schedule')
        if schedule:
            schedules.append(schedule)
    cfg = schedules[0] if schedules else DEFAULT_SCHEDULE
    if not cfg.get('enabled', True):
        return 24 * 60, []
    if day.weekday() not in cfg['weekdays']:
        return 0, []
    spans = []
    for window in cfg['windows']:
        sh, sm = map(int, window['start'].split(':'))
        eh, em = map(int, window['end'].split(':'))
        start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=tz).timestamp()
        end = datetime(day.year, day.month, day.day, eh, em, tzinfo=tz).timestamp()
        spans.append((start, end))
    return sum(_minutes(e - s) for s, e in spans), spans


def _events(db, start, end):
    """当天所有运行的事件，按时间排序。只取账号执行器与寻访相关的运行。"""
    rows = []
    for run in db.list('run'):
        if run.get('created', 0) >= end:
            continue
        if run.get('mode') not in ('boss_autopilot', 'boss_contact', 'boss_recommend') and not run.get('account_runner'):
            continue
        for event in db.trace(run['id']):
            if start <= event.get('at', 0) < end:
                rows.append({**event, 'run_id': run['id']})
    rows.sort(key=lambda e: e['at'])
    return rows


def _cause_from_history(entry):
    """状态历史里记录了暂停原因时直接采用（2026-11-23 起记录）；旧记录返回 None，按事件推断。"""
    reason = entry.get('reason') or ''
    if entry.get('actor') == 'admin' or reason == 'manual_stop':  # 12-24：人工停机后保持暂停
        return 'admin'
    if reason.startswith('selection_blocked'):
        return 'selection'
    if reason.startswith('executor_error') or reason == 'auto_restart_exhausted':
        return 'task_error'
    if reason == 'platform_risk_notice':
        return 'platform_risk'
    if reason == 'service_restart' or reason.startswith('auto_resume_failed'):
        return 'service_restart'
    return None


def _pauses(db, start, end, events, now):
    """任务状态历史里当天的暂停区间，并推断原因与恢复后是否立刻通过。"""
    items = []
    for member in db.list('account_task'):
        history = sorted(member.get('history', []), key=lambda h: h.get('at', 0))
        for index, entry in enumerate(history):
            at = entry.get('at', 0)
            if entry.get('status') != 'paused' or not start <= at < end:
                continue
            resumed_entry = next((h for h in history[index + 1:] if h.get('status') == 'running'), None)
            resumed = resumed_entry['at'] if resumed_entry else None
            cause = _cause_from_history(entry)
            for event in ([] if cause else reversed(events)):
                if event['at'] > at + 5:
                    continue
                if event['at'] < at - 120:
                    break
                found = _classify(event)
                if found and found[1] in ('paused', 'stopped', 'manual', 'waiting'):
                    cause = found[0]
                    break
            quick_pass = False
            # 系统自动重启不是“手动恢复后立刻通过”，不计入。
            if resumed and resumed_entry.get('reason') not in ('auto_restart_after_error', 'auto_restart_browser_closed'):
                for event in events:
                    if resumed <= event['at'] <= resumed + QUICK_PASS_SECONDS:
                        found = _classify(event)
                        if found and found[0] == cause and found[1] in ('auto_recovered', 'isolated'):
                            quick_pass = True
                            break
            items.append({'task_id': member['id'], 'paused_at': at, 'resumed_at': resumed,
                          'actor': entry.get('actor'), 'reason': entry.get('reason'),
                          'resumed_by': resumed_entry.get('actor') if resumed_entry else None,
                          'minutes': _minutes((resumed or min(end, now)) - at),
                          'cause': cause, 'quick_pass_after_resume': quick_pass})
    items.sort(key=lambda p: p['paused_at'])
    return items


def _held_minutes(events, category, release_markers, end, now):
    """某类“暂缓”从第一次出现到被解除（出现解除事件或当天结束）累计的分钟数。"""
    total = 0
    since = None
    for event in events:
        found = _classify(event)
        if found and found[0] == category and since is None:
            since = event['at']
        elif since is not None and any(marker in str(event.get('message', '')) for marker in release_markers):
            total += event['at'] - since
            since = None
    if since is not None:
        total += min(end, now) - since
    return _minutes(total)


def outcomes(cases, start, end, db=None):
    """按岗位统计当天结果，以及来信到我方下一条消息的响应时长。"""
    per_job = []
    latencies = []
    unanswered = 0
    for case in cases:
        row = {'job': case.get('job', {}).get('label', ''), 'first_contacts': 0, 'messages_sent': 0,
               'replies': 0, 'resumes_archived': 0, 'delivery_unknown': 0, 'opt_out': 0, 'handoff': 0}
        for person in case.get('candidates', {}).values():
            if person.get('alias_of'):
                continue
            outbox = person.get('outbox', [])
            for message in outbox:
                sent = message.get('sent_at') or message.get('observed_at')
                claimed = message.get('claimed_at') or message.get('created_at', 0)
                if message.get('status') == 'sent' and sent and start <= sent < end:
                    key = 'first_contacts' if message.get('intent') == 'first_contact' else 'messages_sent'
                    row[key] += 1
                if message.get('status') == 'delivery_unknown' and start <= claimed < end:
                    row['delivery_unknown'] += 1
            for incoming in person.get('inbox', []):
                at = incoming.get('observed_at', 0)
                if not start <= at < end:
                    continue
                row['replies'] += 1
                answers = [m.get('claimed_at') or m.get('sent_at') for m in outbox
                           if (m.get('claimed_at') or m.get('sent_at') or 0) >= at and m.get('status') in ('sent', 'delivery_unknown', 'sending')]
                if answers:
                    latencies.append(min(answers) - at)
                else:
                    unanswered += 1
        for entry in __import__('cloakup.case_audit',fromlist=['x']).entries(case, db, since=start, until=end):
            kind = entry.get('kind')
            if kind == 'resume_file_archived':
                row['resumes_archived'] += 1
            elif kind == 'candidate_opt_out':
                row['opt_out'] += 1
            elif kind == 'consultant_handoff':
                row['handoff'] += 1
        per_job.append(row)
    summary = None
    if latencies:
        ordered = sorted(latencies)
        summary = {'count': len(ordered), 'median_minutes': _minutes(statistics.median(ordered)),
                   'p90_minutes': _minutes(ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]),
                   'max_minutes': _minutes(ordered[-1])}
    return per_job, summary, unanswered


_outcomes = outcomes


CONVERSATION_ISSUES = {
    'unanswered_streak': '对方未回复时我方已连续主动发了 3 条及以上',
    'night_proactive': '在 9–20 点以外主动发消息（不是回复对方来信）',
    'short_gap': '对方未回复时，两条主动消息间隔不足 48 小时',
    'unread_chase': '上一条对方还没读，又追发了一条',
    'after_decline': '对方表示拒绝或暂不考虑之后，我方仍主动发消息',
    'off_topic': '提到联系方式，但对方从未问过联系方式',
}


def _conversation_quality(cases, start, end, tz):
    """逐个候选人检查当天我方主动消息是否让人不适。只看当天有我方消息的对话。"""
    from .autonomy import intent_labels
    issues = []
    checked = 0
    for case in cases:
        for person in case.get('candidates', {}).values():
            if person.get('alias_of'):
                continue
            outs = sorted([(m.get('sent_at') or m.get('claimed_at'), m) for m in person.get('outbox', [])
                           if m.get('status') in ('sent', 'delivery_unknown', 'sending') and (m.get('sent_at') or m.get('claimed_at'))],
                          key=lambda x: x[0])
            if not any(start <= at < end for at, _ in outs):
                continue
            checked += 1
            ins = sorted([(m.get('observed_at') or 0, m) for m in person.get('inbox', [])
                          if not m.get('platform_control')], key=lambda x: x[0])
            timeline = sorted([(at, 'out', m) for at, m in outs] + [(at, 'in', m) for at, m in ins], key=lambda x: x[0])
            found = {}
            streak = 0
            previous = None
            declined = False
            asked_contact = False
            for at, direction, message in timeline:
                text = message.get('text') or ''
                if direction == 'in':
                    streak = 0
                    labels = set(intent_labels(text))
                    declined = bool(labels & {'decline', 'later'})
                    asked_contact = asked_contact or any(word in text for word in ('联系方式', '电话', '微信', '手机'))
                    previous = (at, 'in', message)
                    continue
                streak += 1
                today = start <= at < end
                proactive = not previous or previous[1] == 'out' or at - previous[0] > 3600
                if today:
                    if streak >= 3:
                        found['unanswered_streak'] = streak
                    hour = datetime.fromtimestamp(at, tz).hour
                    if proactive and not 9 <= hour < 20:
                        found.setdefault('night_proactive', _clock(at, tz))
                    if previous and previous[1] == 'out':
                        if at - previous[0] < 48 * 3600:
                            found.setdefault('short_gap', f"{round((at - previous[0]) / 3600)} 小时")
                        if (previous[2].get('receipt') or {}).get('delivery_status') != 'read':
                            found.setdefault('unread_chase', _clock(at, tz))
                    if declined and proactive:
                        found.setdefault('after_decline', _clock(at, tz))
                    if '联系方式' in text and not asked_contact:
                        found.setdefault('off_topic', _clock(at, tz))
                previous = (at, 'out', message)
            if found:
                issues.append({'job': case.get('job', {}).get('label', ''), 'candidate_id': person.get('id'),
                               'name': (person.get('profile') or {}).get('display_name') or person.get('id'),
                               'issues': found})
    counts = {kind: sum(kind in item['issues'] for item in issues) for kind in CONVERSATION_ISSUES}
    return {'checked': checked, 'flagged': len(issues), 'counts': counts, 'issues': issues}


def _audit_anomalies(cases, start, end, db=None):
    counts = {'delivery_unknown': 0, 'decision_held': 0, 'isolation_verified': 0, 'isolated': 0, 'profile_changed': 0}
    for case in cases:
        for entry in __import__('cloakup.case_audit',fromlist=['x']).entries(case, db, since=start, until=end):
            kind = entry.get('kind')
            if kind == 'delivery_unknown':
                counts['delivery_unknown'] += 1
            elif kind == 'harness_decision_held':
                counts['decision_held'] += 1
            elif kind == 'deferred_chat_verified':
                counts['isolation_verified'] += 1
            elif kind == 'failed_chat_deferred':
                counts['isolated'] += 1
    return counts


def _notifications(db, start, end):
    failed = [n for n in db.list('task_notification')
              if start <= n.get('updated_at', n.get('created_at', 0)) < end and n.get('status') in ('failed', 'unknown')]
    return {'failed': sum(n['status'] == 'failed' for n in failed), 'unknown': sum(n['status'] == 'unknown' for n in failed),
            'kinds': sorted({n.get('kind', '') for n in failed})}


def _todos(db, start, end):
    created = {}
    resolved = 0
    open_at_end = 0
    for todo in db.list('attention'):
        at = todo.get('created_at', 0)
        if start <= at < end:
            created[todo.get('kind', 'other')] = created.get(todo.get('kind', 'other'), 0) + 1
        done = todo.get('resolved_at') or (todo.get('updated_at') if todo.get('status') == 'resolved' else None)
        if done and start <= done < end:
            resolved += 1
        if at < end and (todo.get('status') != 'resolved' or (done and done >= end)):
            open_at_end += 1
    return {'created': created, 'resolved': resolved, 'open_at_end': open_at_end}


def _idle_gaps(events, spans, pauses, now):
    """计划时段内超过 IDLE_GAP_MINUTES 没有任何执行记录、且不是暂停或休息造成的空档。"""
    gaps = []
    ordered = sorted(events, key=lambda e: e['at'])
    for span_start, span_end in spans:
        span_limit = min(span_end, now)
        if span_start >= span_limit:
            continue
        points = sorted({span_start, span_limit} | {e['at'] for e in ordered if span_start < e['at'] < span_limit})
        for previous, current in zip(points, points[1:]):
            if current - previous < IDLE_GAP_MINUTES * 60:
                continue
            paused = any(p['paused_at'] <= previous and (p['resumed_at'] or float('inf')) >= current for p in pauses)
            if paused:
                continue
            last = next((e for e in reversed(ordered) if e['at'] <= previous), None)
            context = _classify(last) if last else None
            gaps.append({'from': previous, 'to': current, 'minutes': _minutes(current - previous),
                         'after': CATEGORIES[context[0]][0] if context else (str(last.get('message', ''))[:60] if last else '时段开始')})
    return gaps


def _anomaly_table(events, audit_counts, notifications, pauses, end):
    table = {}

    def bump(category, outcome, at=None, amount=1):
        row = table.setdefault(category, {'count': 0, 'outcomes': {}, 'first_at': None, 'last_at': None})
        row['count'] += amount
        row['outcomes'][outcome] = row['outcomes'].get(outcome, 0) + amount
        if at:
            row['first_at'] = at if row['first_at'] is None else min(row['first_at'], at)
            row['last_at'] = at if row['last_at'] is None else max(row['last_at'], at)

    for event in events:
        found = _classify(event)
        if found:
            bump(found[0], found[1], event['at'])
    for pause in pauses:
        # 只由状态历史记录的暂停（如服务重启）也要出现在异常表里。
        if pause['cause'] in CATEGORIES and pause['cause'] not in table:
            bump(pause['cause'], 'paused', pause['paused_at'])
    if audit_counts['delivery_unknown']:
        bump('delivery_unknown', 'kept_unknown', amount=audit_counts['delivery_unknown'])
    if audit_counts['decision_held']:
        bump('decision_held', 'retry', amount=audit_counts['decision_held'])
    if audit_counts['isolation_verified']:
        bump('isolation', 'auto_recovered', amount=audit_counts['isolation_verified'])
    if notifications['failed'] or notifications['unknown']:
        bump('notification', 'failed', amount=notifications['failed'] + notifications['unknown'])
    rows = []
    for category, row in table.items():
        name, fixability, handling = CATEGORIES[category]
        caused = [p for p in pauses if p['cause'] == category]  # 'admin' 不属于任何异常类别
        rows.append({'category': category, 'name': name, 'fixability': fixability, 'handling': handling,
                     'count': row['count'], 'outcomes': row['outcomes'], 'first_at': row['first_at'], 'last_at': row['last_at'],
                     'pauses': len(caused), 'paused_minutes': sum(p['minutes'] for p in caused),
                     'quick_pass_after_resume': sum(p['quick_pass_after_resume'] for p in caused)})
    order = {'manual': 0, 'partial': 1, 'auto': 2}
    rows.sort(key=lambda r: (-r['pauses'], order[r['fixability']], -r['count']))
    return rows


def _outreach_levels(db, cases, start, end):
    """12-02 猎聘第 3b 批 Task 7：有级别表的平台（猎聘）当前的首聊级别、每天上限，和当天确认发出的首聊数（系统发出的和管理员按系统记录代点的；回执不明不算）。
    该平台没有岗位时不出这一行；12-03 起 BOSS 也有级别。级别是生成日报时的现值。"""
    from . import outreach_level
    from .job_quota import case_platform
    from .sourcing_platform import adapter_for, has_adapter
    rows = []
    for platform in outreach_level.LEVELS:
        mine = [c for c in cases if case_platform(c) == platform]
        if not mine:
            continue
        sent = sum(1 for c in mine for p in c['candidates'].values() for m in p.get('outbox', [])
                   if m.get('intent') == 'first_contact' and m.get('status') == 'sent' and m.get('approval_actor') in ('automation', 'admin_on_behalf') and start <= (m.get('claimed_at') or m.get('sent_at') or 0) < end)
        rows.append({'platform': platform, 'label': (adapter_for(platform).label if has_adapter(platform) else '') or platform,
                     'level': outreach_level.current(db, platform), 'daily': outreach_level.limits(db, platform).daily, 'sent': sent})
    return rows


def _batches(events):
    started = submitted = skipped = screened_out = unavailable = 0
    for event in events:
        message = str(event.get('message', ''))
        if message.startswith('开始主动开聊批次'):
            started += 1
        found = re.search(r'主动开聊批次结束，已提交 (\d+) 次', message)
        if found:
            submitted += int(found.group(1))
        if '暂不联系' in message:
            skipped += 1
        if '不符合本岗位必须项' in message:
            screened_out += 1
        if message.startswith('初筛暂不可用（'):  # 只数单人初筛失败；岗位让位消息里也有这几个字
            unavailable += 1
    return {'started': started, 'submitted': submitted, 'skipped_after_review': skipped,
            'screened_out_after_review': screened_out, 'screening_unavailable': unavailable}


def _suggestions(report):
    tips = []
    for row in report['anomalies']:
        if row['quick_pass_after_resume']:
            tips.append(f"{row['name']}：{row['quick_pass_after_resume']} 次暂停在手动恢复后立刻通过，说明这类情况多数不需要人，可考虑纳入自动恢复。")
        if row['category'] == 'release_changed':
            tips.append('出现发布版本不一致：确认是否有运行中直接发布的情况；岗位问答以外的发布请在暂停后进行。')
    held = report['operations']['outreach_held_minutes']
    if held.get('isolation', 0) >= 60:
        tips.append(f"隔离会话让新开聊暂缓了约 {held['isolation']} 分钟：请在工作台核对隔离会话，确认无误可允许开聊例外。")
    if held.get('greeting', 0) >= 60:
        tips.append(f"首聊话术核验未通过，新开聊暂缓约 {held['greeting']} 分钟：请核对岗位话术设置。")
    gaps = report['operations']['idle_gaps']
    if gaps:
        longest = max(gaps, key=lambda g: g['minutes'])
        tips.append(f"执行时段内有 {len(gaps)} 段超过 {IDLE_GAP_MINUTES} 分钟没有任何执行记录，最长 {longest['minutes']} 分钟（{longest['from_clock']}–{longest['to_clock']}，之前是“{longest['after']}”），心跳正常但没有进展时需排查。")
    latency = report['outcomes']['reply_latency']
    if latency and latency['p90_minutes'] >= 60:
        tips.append(f"来信响应偏慢：90% 的来信在 {latency['p90_minutes']} 分钟内处理，最长 {latency['max_minutes']} 分钟；可检查收件是否被开聊批次或异常长时间占住。")
    if report['outcomes']['unanswered_replies']:
        tips.append(f"当天有 {report['outcomes']['unanswered_replies']} 条来信到日终仍未处理，第二天优先跟进。")
    totals = report['outcomes']['totals']
    if totals['delivery_unknown']:
        tips.append(f"有 {totals['delivery_unknown']} 条消息送达未确认：不会自动重发，请在沟通记录中核对。")
    if report['window_minutes'] and not totals['first_contacts'] and not any(held.values()) and report['operations']['batches']['started'] == 0:
        tips.append('执行时段内没有任何开聊批次，也没有记录到暂缓原因：请确认岗位是否开启新开聊、当天额度设置是否为 0。')
    conversation = report.get('conversation') or {}
    if conversation.get('flagged'):
        worst = ', '.join(f"{CONVERSATION_ISSUES[k]} {v} 人" for k, v in conversation['counts'].items() if v)
        tips.append(f"对话体验：{conversation['flagged']} 位候选人的对话有不适问题（{worst}）。请在工作台逐个核对，必要时人工接续或停止跟进。")
    if not report['event_count'] and report['window_minutes']:
        tips.append('执行时段内没有任何执行记录：确认服务与任务当天是否在运行。')
    return tips


def build(db, cases, day: date, *, tz=None, now=None):
    tz = tz or report_timezone()
    now = time.time() if now is None else now
    start, end = day_bounds(day, tz)
    events = _events(db, start, end)
    window_minutes, spans = _window_minutes(db, day, tz)
    pauses = _pauses(db, start, end, events, now)
    per_job, latency, unanswered = outcomes(cases, start, end, db)
    audit_counts = _audit_anomalies(cases, start, end, db)
    notifications = _notifications(db, start, end)
    anomalies = _anomaly_table(events, audit_counts, notifications, pauses, end)
    totals = {key: sum(row[key] for row in per_job) for key in
              ('first_contacts', 'messages_sent', 'replies', 'resumes_archived', 'delivery_unknown', 'opt_out', 'handoff')}
    gaps = _idle_gaps(events, spans, pauses, now)
    for gap in gaps:
        gap.update(from_clock=_clock(gap['from'], tz), to_clock=_clock(gap['to'], tz))
    active_minutes = len({int(e['at'] // 60) for e in events if any(s <= e['at'] < t for s, t in spans)})
    report = {
        'id': day.isoformat(), 'version': VERSION, 'day': day.isoformat(), 'timezone': str(tz),
        'generated_at': now, 'complete': now >= end,
        'window_minutes': window_minutes, 'event_count': len(events),
        'outcomes': {'per_job': per_job, 'totals': totals, 'reply_latency': latency, 'unanswered_replies': unanswered},
        'anomalies': anomalies,
        'pauses': [{**p, 'paused_clock': _clock(p['paused_at'], tz),
                    'resumed_clock': _clock(p['resumed_at'], tz) if p['resumed_at'] else None,
                    'cause_name': ('管理员暂停' + (f"（{p['reason']}）" if p['reason'] not in (None, 'manual') else '')) if p['cause'] == 'admin'
                    else CATEGORIES[p['cause']][0] + (f"（{p['reason'].split(':', 1)[1]}）" if p['reason'] and ':' in p['reason'] else '') if p['cause']
                    else '手动暂停或原因未记录'} for p in pauses],
        'todos': _todos(db, start, end),
        'notifications': notifications,
        'operations': {
            'active_minutes_in_window': active_minutes,
            'paused_minutes': sum(p['minutes'] for p in pauses),
            'outreach_held_minutes': {
                'isolation': _held_minutes(events, 'isolation', ('开始主动开聊批次', '隔离会话已通过只读复核'), end, now),
                'greeting': _held_minutes(events, 'greeting', ('开始主动开聊批次',), end, now),
                'release_changed': _held_minutes(events, 'release_changed', ('开始主动开聊批次', '本轮已检查'), end, now),
            },
            'idle_gaps': gaps,
            'batches': _batches(events),
        },
    }
    report['outreach_levels'] = _outreach_levels(db, cases, start, end)
    report['conversation'] = _conversation_quality(cases, start, end, tz)
    report['suggestions'] = _suggestions(report)
    return report


def render_markdown(report):
    lines = [f"# 执行日报 {report['day']}", '']
    if not report['complete']:
        lines += ['> 当天尚未结束，以下为截至生成时的数据。', '']
    totals = report['outcomes']['totals']
    manual = [r for r in report['anomalies'] if r['fixability'] == 'manual']
    paused = report['operations']['paused_minutes']
    lines += ['## 概览', '',
              f"- 主动开聊 {totals['first_contacts']} 次，其他消息 {totals['messages_sent']} 条，收到来信 {totals['replies']} 条，归档简历 {totals['resumes_archived']} 份",
              f"- 计划执行 {report['window_minutes']} 分钟；任务暂停累计 {paused} 分钟（{len(report['pauses'])} 次）；超过 {IDLE_GAP_MINUTES} 分钟无执行记录的空档累计 {sum(g['minutes'] for g in report['operations']['idle_gaps'])} 分钟",
              f"- 异常 {len(report['anomalies'])} 类，其中需人工处理 {len(manual)} 类；待办新增 {sum(report['todos']['created'].values())} 条，日终未处理 {report['todos']['open_at_end']} 条",
              *(f"- {row['label']}首聊级别：L{row['level']}（每天上限 {row['daily']}），今日已发 {row['sent']}" for row in report.get('outreach_levels') or []),
              '']
    lines += ['## 异常与自动修复', '']
    if report['anomalies']:
        lines += ['| 异常 | 次数 | 结果 | 能否自动修复 | 造成暂停 | 处理方式 |', '| --- | --- | --- | --- | --- | --- |']
        names = {'auto_recovered': '自动恢复', 'isolated': '只放下单条', 'paused': '暂停任务', 'retry': '重试中', 'stopped': '停止',
                 'outreach_held': '暂缓开聊', 'skipped': '放下该候选人', 'waiting': '等待', 'manual': '待人工', 'kept_unknown': '保留未知', 'failed': '失败', 'job_not_validated': '岗位停发', 'needs_rebind': '岗位待重新绑定',
                 'job_exhausted': '当天让出', 'job_screened_out': '暂时让位', 'job_held': '放下该岗位', 'started': '开始', 'done': '完成', 'admin_manual': '不接手', 'matched': '已对上', 'raised': '调高', 'lowered': '调低', 'kept_lowest': '已是最低档', 'hold_waived': '管理员破例'}
        for row in report['anomalies']:
            outcomes = '、'.join(f"{names.get(k, k)} {v}" for k, v in row['outcomes'].items())
            pause = f"{row['pauses']} 次 / {row['paused_minutes']} 分钟" if row['pauses'] else '无'
            lines.append(f"| {row['name']} | {row['count']} | {outcomes} | {FIXABILITY[row['fixability']]} | {pause} | {row['handling']} |")
    else:
        lines.append('当天没有记录到异常。')
    lines.append('')
    if report['pauses']:
        lines += ['### 暂停记录', '']
        for p in report['pauses']:
            resumed = p['resumed_clock'] or '当天未恢复'
            extra = '；恢复后立刻通过' if p['quick_pass_after_resume'] else ''
            lines.append(f"- {p['paused_clock']} → {resumed}（{p['minutes']} 分钟）：{p['cause_name']}{extra}")
        lines.append('')
    ops = report['operations']
    lines += ['## 操作分析', '',
              f"- 开聊批次 {ops['batches']['started']} 次，提交 {ops['batches']['submitted']} 次，审阅后暂不联系 {ops['batches']['skipped_after_review']} 位，不符合必须项 {ops['batches']['screened_out_after_review']} 位，初筛暂不可用 {ops['batches']['screening_unavailable']} 次"]
    held = {k: v for k, v in ops['outreach_held_minutes'].items() if v}
    if held:
        labels = {'isolation': '隔离会话', 'greeting': '话术核验', 'release_changed': '版本不一致'}
        lines.append('- 新开聊暂缓：' + '，'.join(f"{labels[k]} {v} 分钟" for k, v in held.items()))
    latency = report['outcomes']['reply_latency']
    if latency:
        lines.append(f"- 来信响应：{latency['count']} 条，中位 {latency['median_minutes']} 分钟，90% 在 {latency['p90_minutes']} 分钟内，最长 {latency['max_minutes']} 分钟")
    if report['outcomes']['unanswered_replies']:
        lines.append(f"- 日终仍未处理的来信 {report['outcomes']['unanswered_replies']} 条")
    for gap in ops['idle_gaps']:
        lines.append(f"- 空档 {gap['from_clock']}–{gap['to_clock']}（{gap['minutes']} 分钟），之前：{gap['after']}")
    lines.append('')
    if report['outcomes']['per_job']:
        lines += ['### 分岗位', '', '| 岗位 | 开聊 | 其他消息 | 来信 | 简历 | 送达未确认 |', '| --- | --- | --- | --- | --- | --- |']
        for row in report['outcomes']['per_job']:
            lines.append(f"| {row['job']} | {row['first_contacts']} | {row['messages_sent']} | {row['replies']} | {row['resumes_archived']} | {row['delivery_unknown']} |")
        lines.append('')
    conversation = report.get('conversation') or {}
    lines += ['## 对话体验', '']
    if not conversation.get('checked'):
        lines.append('当天没有我方发出的消息。')
    elif not conversation.get('flagged'):
        lines.append(f"检查了当天有我方消息的 {conversation['checked']} 段对话，没有发现让人不适的情况。")
    else:
        lines.append(f"检查了当天有我方消息的 {conversation['checked']} 段对话，{conversation['flagged']} 段有问题：")
        lines.append('')
        lines += ['| 候选人 | 岗位 | 问题 |', '| --- | --- | --- |']
        for item in conversation['issues'][:30]:
            detail = '；'.join(f"{CONVERSATION_ISSUES[k]}（{v}）" for k, v in item['issues'].items())
            lines.append(f"| {item['name']} | {item['job']} | {detail} |")
    lines.append('')
    lines += ['## 建议', '']
    lines += [f'- {tip}' for tip in report['suggestions']] or ['- 当天没有需要调整的地方。']
    return '\n'.join(lines) + '\n'


def _write_file(root, report):
    path = Path(root) / 'reports' / f"{report['id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.md.tmp')
    tmp.write_text(report['markdown'], encoding='utf-8')
    tmp.replace(path)


def generate(manager, day: date, *, now=None):
    report = build(manager.db, manager.cases.list(), day, now=now)
    report['markdown'] = render_markdown(report)
    manager.db.put(KIND, report['id'], report)
    _write_file(manager.root, report)
    return report


def _first_activity_day(db, tz):
    created = [run.get('created') for run in db.list('run') if run.get('created')]
    return datetime.fromtimestamp(min(created), tz).date() if created else None


def ensure(manager, *, now=None):
    """生成所有已结束、但还没有完整报告的日期（含停机错过的），最多回补 BACKFILL_DAYS 天。"""
    tz = report_timezone()
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, tz)
    latest = (local - READY_AFTER).date() - timedelta(days=1)
    first = _first_activity_day(manager.db, tz)
    if first is None or latest < first:
        return []
    existing = {r['id']: r for r in manager.db.list(KIND)}
    made = []
    day = max(first, latest - timedelta(days=BACKFILL_DAYS - 1))
    while day <= latest:
        prior = existing.get(day.isoformat())
        if not prior or not prior.get('complete') or prior.get('version') != VERSION:
            made.append(generate(manager, day, now=now)['id'])
        elif not (Path(manager.root) / 'reports' / f'{prior["id"]}.md').exists():
            # 报告目录换成本机挂载后，已有报告补写一份文件，不重算。
            _write_file(manager.root, prior)
        day += timedelta(days=1)
    return made


def listing(db):
    rows = []
    for report in db.list(KIND):
        totals = report['outcomes']['totals']
        rows.append({'day': report['day'], 'complete': report['complete'], 'generated_at': report['generated_at'],
                     'first_contacts': totals['first_contacts'], 'replies': totals['replies'],
                     'resumes_archived': totals['resumes_archived'],
                     'manual_anomalies': sum(r['fixability'] == 'manual' for r in report['anomalies']),
                     'pauses': len(report['pauses'])})
    return sorted(rows, key=lambda r: r['day'], reverse=True)
